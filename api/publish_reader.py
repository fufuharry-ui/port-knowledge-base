"""Eager immutable-generation reads. A request owns exactly one in-memory view."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from api import publish_store as store
from api import publish_transactions as tx
from api.publish_binding import PublishError, read, require, present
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
    busy: bool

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
            item.update(id=doc, **state)
            result.append(item)
        return sorted(result, key=lambda d: d.get("ingested_at", ""), reverse=True)


class PublishedSnapshotReader:
    def __init__(self, base, cfg=None):
        self.base = Path(base)
        self.cfg = cfg or load_compile_runtime_config(self.base)

    def load(self):
        try:
            with tx.PUBLISH_STATE_LOCK:
                row, _, busy = tx.verify_online_active(self.base, self.cfg)
                return self._load(row, busy)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise PublishError("snapshot_corrupt") from None

    def _load(self, row, busy):
        root = self.base / store.PUB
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
            metadata[doc] = read(folder / "meta.yaml")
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
                                 *graphs, metadata, texts, summaries, busy)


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
