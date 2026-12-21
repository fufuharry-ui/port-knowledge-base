"""Immutable objects, strict migration inventory and permanent allocation proofs."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath, PurePosixPath
import shutil

import yaml

from api import durable_fs as fs
from api.publish_binding import (
    PublishError, digest_ok, entries, local_binding, parse_yaml, present, read, require, token,
)
from api.runtime_guard import redirected
from scripts.consistency import (
    _doc_evidence, _digest, _graph as validate_graph, _pair_key, find_contradiction_candidates,
)

EMPTY_SEED = b"ontology_tree: []\n"
PUB = "meta/published"
RECEIPTS = ".runtime/job-receipts"
KINDS = {"bootstrap", "upload", "recompile", "new_version", "delete"}


def sha(payload):
    return sha256(payload).hexdigest()


def encode(data):
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode()


def ontology_tree(seed, active):
    """Resolve parents only after registering *all* nodes. Never silently reparent."""
    require(isinstance(seed, dict) and isinstance(seed.get("ontology_tree"), list), "invalid_seed")
    terms = {}
    stack = [(row, None) for row in seed["ontology_tree"]]
    for group in active:
        require(isinstance(group, list), "invalid_ontology")
        stack.extend((row, None) for row in group)
    visited = set()
    while stack:
        row, container = stack.pop()
        require(isinstance(row, dict) and id(row) not in visited, "invalid_ontology")
        visited.add(id(row))
        name = row.get("term")
        parent = row.get("parent", container)
        definition = row.get("definition", "")
        children = row.get("children", [])
        require(isinstance(name, str) and name.strip() and isinstance(definition, str)
                and isinstance(children, list) and (parent is None or isinstance(parent, str))
                and (container is None or parent == container), "invalid_ontology")
        item = {"term": name, "parent": parent or None, "definition": definition, "children": []}
        require(name not in terms or terms[name] == item, "conflicting_term")
        terms[name] = item
        stack.extend((child, name) for child in children)
    done = set()
    for name in terms:
        chain = set()
        while name and name not in done:
            require(name in terms, "dangling_parent")
            require(name not in chain, "ontology_cycle")
            chain.add(name)
            name = terms[name]["parent"]
        done.update(chain)
    roots = []
    for name in sorted(terms):
        row = terms[name]
        (terms[row["parent"]]["children"] if row["parent"] else roots).append(row)
    reached = set()
    pending = list(roots)
    while pending:
        row = pending.pop()
        require(row["term"] not in reached, "ontology_duplicate")
        reached.add(row["term"])
        pending.extend(row["children"])
    require(reached == terms.keys(), "ontology_unreachable")
    return {"ontology_tree": roots, "total_nodes": len(terms)}


def _by_id(rows):
    require(isinstance(rows, list), "invalid_index")
    result = {}
    for row in rows:
        require(isinstance(row, dict) and token(row.get("id")), "invalid_document_id")
        require(row["id"] not in result, "duplicate_id")
        result[row["id"]] = row
    return result


def legacy_identity(index, raw_dir):
    result = {}
    for key, doc in _by_id(index["documents"]).items():
        evidence = _doc_evidence(doc, raw_dir)
        result[key] = {k: evidence[k] for k in ("title", "full_text_sha256")}
    return result


def _view_identity(index, raw, kg, entity):
    docs = legacy_identity(index, raw)
    pairs = find_contradiction_candidates(kg["edges"], entity["edges"])
    return {"documents": docs, "pairs": {
        _pair_key(a, b): pair_hash(docs, a, b) for a, b in pairs if a in docs and b in docs
    }}


def pair_hash(identity, a, b):
    return _digest({key: identity[key]["full_text_sha256"] for key in (a, b)})


def _graph(path):
    result = read(path) if present(path) else {"edges": []}
    validate_graph(result, entity=path.name == "entity_relations.yaml")
    return result


def _original(base, meta, optional):
    raw = meta.get("source_original")
    require(isinstance(raw, str) and raw.strip() and "\0" not in raw, "invalid_source_original")
    rel = PurePosixPath(raw.replace("\\", "/"))
    require(not PureWindowsPath(raw).anchor and not rel.anchor and len(rel.parts) > 1
            and rel.parts[0] == "originals" and ".." not in rel.parts
            and all(":" not in s for s in rel.parts), "invalid_source_original")
    path = base / rel
    root = base / "originals"
    require(not redirected(root) and path.resolve().is_relative_to(root.resolve()),
            "invalid_source_original")
    expected = meta.get("file_hash")
    require(isinstance(expected, str) and expected.startswith("sha256:")
            and digest_ok(expected[7:]), "invalid_file_hash")
    if optional and not present(path):
        return path, None
    require(present(path) and path.is_file(), "missing_original")
    payload = path.read_bytes()
    require("sha256:" + sha(payload) == expected, "original_hash_mismatch")
    return path, payload


@dataclass
class Inventory:
    documents: dict
    versions: dict
    derived: dict
    index: dict
    generation: dict
    unreferenced_legacy_files: list[str]


def inventory(base: Path, seed: bytes):
    """Collect bytes once. No catalogue fallback, mutation, or inferred global seed."""
    try:
        return _inventory(base, seed)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, RecursionError):
        raise PublishError("invalid_legacy_input") from None


def _inventory(base, seed):
    for name in ("raw", "originals", "wiki", "meta", "meta/ontology", "meta/relations"):
        require(not redirected(base / name), "redirected_legacy_path")
    raw = base / "raw"
    metas = {}
    for p in sorted(raw.glob("*.meta.yaml")):
        meta = read(p)
        doc = meta.get("id")
        require(token(doc) and doc + ".meta.yaml" == p.name and doc not in metas,
                "invalid_meta_id")
        require(meta.get("status") in ("raw", "error", "compiled"), "invalid_meta_status")
        metas[doc] = meta
    index_path = base / "wiki/index.yaml"
    index = read(index_path) if present(index_path) else {"documents": []}
    active = _by_id(index.get("documents"))
    require(active.keys() <= metas.keys(), "index_doc_missing_meta")
    require(all(metas[d]["status"] == "compiled" for d in active), "index_meta_status_conflict")
    kg = _graph(base / "meta/relations/knowledge_graph.yaml")
    entity = _graph(base / "meta/ontology/entity_relations.yaml")
    docs, versions, derived, used, nodes = {}, {}, {}, set(), []
    for doc, meta in metas.items():
        status = meta["status"]
        require(status != "compiled" or doc in active, "compiled_missing_index")
        original, payload = _original(base, meta, status == "error")
        version = {"meta.yaml": encode(meta)}
        if payload is not None:
            used.add(original)
            version["original"] = payload
        text = raw / f"{doc}.txt"
        if present(text):
            version["raw.txt"] = text.read_bytes()
            version["raw.txt"].decode("utf8")
            used.add(text)
        else:
            require(status == "error", "missing_raw_text")
        docs[doc] = dict(status="compiled" if status == "compiled" else "legacy_" + status,
                         original_present=payload is not None, doc_version_id="V1")
        versions[doc] = version
        if status != "compiled":
            continue
        require(active[doc].get("file_hash", meta["file_hash"]) == meta["file_hash"],
                "index_hash_mismatch")
        docs[doc]["compile_id"] = "C1"
        artifacts = {}
        for folder, kind in (("wiki", "summary"), ("meta/ontology", "ontology"),
                             ("meta/relations", "relations")):
            path = base / folder / f"{doc}.{kind}.yaml"
            if kind == "relations" and not present(path):
                continue
            item = read(path)
            require(item.get("doc_id") == doc, "artifact_id_conflict")
            if kind == "summary":
                require(isinstance(item.get("abstract"), str), "invalid_summary")
            elif kind == "ontology":
                nodes.append(item.get("ontology_nodes"))
            else:
                require(isinstance(item.get("relations"), list), "invalid_relations")
            artifacts[kind + ".yaml"] = encode(item)
            used.add(path)
        derived[doc] = artifacts
    tree = ontology_tree(parse_yaml(seed), nodes)
    candidates = ("originals/**/*", "raw/*.txt", "wiki/*.summary.yaml",
                  "meta/ontology/*.ontology.yaml", "meta/relations/*.relations.yaml")
    extras = sorted(p.relative_to(base).as_posix() for pattern in candidates
                    for p in base.glob(pattern) if p.is_file() and p not in used)
    generation = {"legacy_view_identity.yaml": encode(_view_identity(index, raw, kg, entity)),
                  "index.yaml": encode(index), "global_ontology.yaml": encode(tree),
                  "knowledge_graph.yaml": encode(kg), "entity_relations.yaml": encode(entity)}
    return Inventory(docs, versions, derived, index, generation, extras)


def claim(job, slot, target):
    parts = target.split("/")
    require(token(job) and token(slot) and all(map(token, parts))
            and len(parts) == {"versions": 3, "derived": 4, "generations": 2}.get(parts[0]),
            "unsafe_claim")
    return dict(claim_slot=slot, target=target,
                building="/".join(parts[:-1] + [f".building-{job}-{slot}"]))


def check_claims(claims, job):
    require(isinstance(claims, list), "invalid_claims")
    slots, targets = set(), set()
    for c in claims:
        require(isinstance(c, dict) and isinstance(c.get("target"), str)
                and c == claim(job, c.get("claim_slot"), c["target"])
                and c["claim_slot"] not in slots and c["target"] not in targets, "invalid_claims")
        slots.add(c["claim_slot"])
        targets.add(c["target"])


def safe_path(root, rel):
    require(isinstance(rel, str) and all(map(token_path_component, rel.split("/"))), "unsafe_path")
    path = root
    for part in rel.split("/"):
        path = path / part
        require(not redirected(path), "redirected_evidence")
    return path


def token_path_component(part):
    return token(part) or part == ".owner.yaml" or (
        part.startswith(".building-") and token(part[1:]))


def publish_object(root, c, job, library, files):
    check_claims([c], job)
    private, target = (safe_path(root, c[k]) for k in ("building", "target"))
    require(not present(target), "target_exists")
    fs.durable_makedirs(private, exist_ok=False)
    owner = dict(job_id=job, library_id=library, claim_slot=c["claim_slot"])
    fs.durable_write_yaml(private / ".owner.yaml", owner, no_overwrite=True)
    for name, payload in files.items():
        require(token(name), "invalid_payload_name")
        fs.durable_write_bytes(private / name, payload, no_overwrite=True)
    fs.durable_publish_directory(private, target)


def _check_owner(path, owner, private):
    require(path.is_dir(), "invalid_claim")
    marker = path / ".owner.yaml"
    if present(marker):
        require(read(marker) == owner, "owner_mismatch")
        return
    require(private, "missing_owner")
    for p in entries(path):
        require(p.name.startswith(".owner.yaml.") and p.suffix == ".tmp"
                and p.is_file() and not redirected(p), "unknown_private_content")
        try:
            data = parse_yaml(p.read_bytes())
        except PublishError as exc:
            if str(exc) == "invalid_yaml":
                continue  # a torn temporary owner, never a formal owner
            raise
        if isinstance(data, dict):
            require(all(data.get(k, v) == v for k, v in owner.items()), "owner_mismatch")


def remove_claims(root, claims, job, library, references):
    check_claims(claims, job)
    remove = []
    for c in reversed(claims):
        owner = dict(job_id=job, library_id=library, claim_slot=c["claim_slot"])
        for field in ("building", "target"):
            path = safe_path(root, c[field])
            if present(path):
                require(c[field] not in references, "object_referenced")
                _check_owner(path, owner, field == "building")
                remove.append(path)
    for path in remove:
        shutil.rmtree(path)
        fs.fsync_parent_directory(path)


def ledger_bytes(ids):
    require(isinstance(ids, list) and all(map(token, ids)) and len(set(ids)) == len(ids),
            "invalid_ids")
    return b"".join((json.dumps({"doc_id": doc}, separators=(",", ":")) + "\n").encode()
                    for doc in ids)


def watermark(payload):
    return dict(bytes_len=len(payload), line_count=payload.count(b"\n"), prefix_sha256=sha(payload))


def append_ledger(path, payload):
    previous = path.read_bytes() if present(path) else b""
    require(payload.startswith(previous), "ledger_not_append_only")
    fs.durable_write_bytes(path, payload)


def validate_prefix(payload, row):
    wm = row.get("ledger_watermark")
    require(isinstance(wm, dict) and all(type(wm.get(k)) is int and wm[k] >= 0
                                        for k in ("bytes_len", "line_count"))
            and digest_ok(wm.get("prefix_sha256")), "invalid_watermark")
    prefix = payload[:wm["bytes_len"]]
    require(watermark(prefix) == wm and (not prefix or prefix.endswith(b"\n")), "ledger_prefix")
    ids = row.get("allocated_ids")
    ledger_bytes(ids)
    try:
        actual = [json.loads(line)["doc_id"] for line in prefix.splitlines()]
    except (KeyError, ValueError, TypeError):
        raise PublishError("invalid_ledger") from None
    require(ledger_bytes(actual) == prefix and set(ids) <= set(actual), "ledger_ids")


def prove_allocations(payload, rows, registry):
    proven = set()
    for row in rows:
        validate_prefix(payload, row)
        proven.update(row["allocated_ids"])
    ordered = sorted(rows, key=lambda row: row["ledger_watermark"]["bytes_len"])
    require(ordered and ordered[-1]["ledger_watermark"] == watermark(payload), "unproven_tail")
    ledger_bytes(registry)
    require(set(registry) == proven and len(proven) == len(payload.splitlines()), "registry_mismatch")


def bootstrap_claims(inv, job):
    targets = [f"versions/{doc}/V1" for doc in inv.versions]
    targets += [f"derived/{doc}/V1/C1" for doc in inv.derived]
    targets.append("generations/G1")
    return [claim(job, str(i), target) for i, target in enumerate(targets)]


def build_bootstrap(root, inv, claims, library, job, seed_hash):
    require(claims == bootstrap_claims(inv, job))
    objects = {}
    for c in claims[:-1]:
        kind, doc, *_ = c["target"].split("/")
        files = (inv.versions if kind == "versions" else inv.derived)[doc]
        publish_object(root, c, job, library, files)
        folder = root / c["target"]
        objects[c["target"]] = {p.name: fs.sha256_file(p) for p in entries(folder)}
    generation = encode(dict(schema_version=2, library_id=library, job_id=job,
                             generation_id="G1", seed_sha256=seed_hash,
                             documents=inv.documents, objects=objects,
                             files={k: sha(v) for k, v in inv.generation.items()}))
    publish_object(root, claims[-1], job, library,
                   {**inv.generation, "generation.yaml": generation})
    return sha(generation)


ROW_KEYS = {"schema_version", "library_id", "job_id", "kind", "state", "generation_id",
            "generation_sha256", "seed_sha256", "allocated_ids", "ledger_watermark"}


def check_row(row, library, ledger):
    require(isinstance(row, dict) and set(row) == ROW_KEYS and
            type(row["schema_version"]) is int and row["schema_version"] == 2
            and row["library_id"] == library and token(row["job_id"])
            and row["kind"] in KINDS, "invalid_receipt")
    if row["state"] == "COMMITTED":
        require(token(row["generation_id"]) and digest_ok(row["generation_sha256"])
                and digest_ok(row["seed_sha256"]), "invalid_commit")
    else:
        require(row["state"] == "ROLLED_BACK" and row["kind"] != "bootstrap"
                and row["generation_id"] is row["generation_sha256"] is row["seed_sha256"] is None,
                "invalid_rollback")
    validate_prefix(ledger, row)


def _check_files(directory, hashes, extras=()):
    require(isinstance(hashes, dict) and set(hashes) | set(extras)
            == {p.name for p in entries(directory)}, "object_file_set")
    for name, digest in hashes.items():
        require(token_path_component(name) and not redirected(directory / name)
                and fs.sha256_file(directory / name) == digest, "object_digest")


def verify_generation(root, row, registry):
    gen_id, library = row["generation_id"], row["library_id"]
    folder = safe_path(root, f"generations/{gen_id}")
    seed = safe_path(root, f"seeds/{row['seed_sha256']}.yaml")
    path = safe_path(folder, "generation.yaml")
    require(fs.sha256_file(path) == row["generation_sha256"]
            and fs.sha256_file(seed) == row["seed_sha256"], "generation_digest")
    gen = read(path)
    require(all(gen.get(k) == row[k] for k in
                ("schema_version", "library_id", "job_id", "generation_id", "seed_sha256")))
    marker = read(folder / ".owner.yaml")
    require(marker.get("library_id") == library and marker.get("job_id") == row["job_id"]
            and token(marker.get("claim_slot")), "owner_mismatch")
    docs = gen["documents"]
    require(isinstance(docs, dict) and docs.keys() <= set(registry), "unknown_id")
    expected = set()
    for doc, meta in docs.items():
        version = meta["doc_version_id"]
        require(token(doc) and token(version) and meta["status"] in
                ("compiled", "legacy_raw", "legacy_error", "deleted"))
        expected.add(f"versions/{doc}/{version}")
        if meta["status"] == "compiled":
            require(token(meta.get("compile_id")))
            expected.add(f"derived/{doc}/{version}/{meta['compile_id']}")
    require(set(gen["objects"]) == expected, "object_set")
    for target, hashes in gen["objects"].items():
        obj = safe_path(root, target)
        _check_files(obj, hashes)
        require(read(obj / ".owner.yaml").get("library_id") == library, "owner_mismatch")
    _check_files(folder, gen["files"], ("generation.yaml", ".owner.yaml"))
    require({"legacy_view_identity.yaml", "index.yaml", "global_ontology.yaml",
             "knowledge_graph.yaml", "entity_relations.yaml"} <= gen["files"].keys())
    return expected | {f"generations/{gen_id}"}


def history_rows(root):
    path = safe_path(root, "applied_history.yaml")
    rows = parse_yaml(path.read_bytes())
    require(isinstance(rows, list) and rows, "invalid_history")
    return rows


def _verify_static(base, pending=None, allowed_tmp=()):
    root = base / PUB
    require(present(root) and not redirected(base / "meta"))
    library = local_binding(base)["library_id"]
    ledger = safe_path(root, "id_allocations.jsonl").read_bytes()
    registry = read(root / "id_registry.yaml")
    require(set(registry) == {"ids"}, "invalid_registry")
    ids = registry["ids"]
    ledger_bytes(ids)
    history = history_rows(root)
    current = read(root / "current.yaml")
    check_row(current, library, ledger)
    require(history[-1] == current, "current_history_mismatch")
    permanent = {}
    receipts = base / RECEIPTS
    for directory in entries(receipts):
        require(directory.name in ("accepted", "terminal") and directory.is_dir()
                and not redirected(directory), "unknown_receipt_directory")
        for p in entries(directory):
            if p in allowed_tmp:
                continue
            require(p.suffix == ".yaml" and token(p.stem), "unknown_receipt")
            data = read(p)
            require(data.get("job_id") == p.stem and data.get("library_id") == library,
                    "receipt_identity")
            if directory.name == "terminal":
                check_row(data, library, ledger)
                permanent[p.stem] = data
            else:
                require(data.get("state") == "ACCEPTED" and data.get("kind") in KINDS
                        and type(data.get("schema_version")) is int and data["schema_version"] == 2,
                        "invalid_acceptance")
    # Only a validated, still-present terminal manifest may bridge the B7 -> B9 gap.
    if pending is not None:
        check_row(pending, library, ledger)
        require(permanent.setdefault(pending["job_id"], pending) == pending, "receipt_mismatch")
    commits, generations, last = {}, set(), 0
    for i, row in enumerate(history):
        check_row(row, library, ledger)
        size = row["ledger_watermark"]["bytes_len"]
        require(row["state"] == "COMMITTED" and row["job_id"] not in commits
                and row["generation_id"] not in generations and size >= last
                and (row["kind"] == "bootstrap") == (i == 0), "invalid_history")
        verify_generation(root, row, ids)
        generations.add(row["generation_id"])
        commits[row["job_id"]] = row
        last = size
    require({job: r for job, r in permanent.items() if r["state"] == "COMMITTED"}
            == commits, "terminal_history_mismatch")
    rows = list(permanent.values())
    prove_allocations(ledger, rows + history, ids)
    require(sum(len(r["allocated_ids"]) for r in rows) == len(ids), "duplicate_allocation")
    return current


def verify_static(base, *, pending=None, allowed_tmp=()):
    try:
        return _verify_static(base, pending, allowed_tmp)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise PublishError("publish_corrupt") from None


def _legacy_views(base):
    root = base / PUB
    current = verify_static(base)
    published = read(root / "generations" / current["generation_id"] / "legacy_view_identity.yaml")
    require(set(published) == {"documents", "pairs"} and
            all(isinstance(v, dict) for v in published.values()), "invalid_view")
    try:
        index_path = base / "wiki/index.yaml"
        index = read(index_path) if present(index_path) else {"documents": []}
        live = _view_identity(index, base / "raw",
                              _graph(base / "meta/relations/knowledge_graph.yaml"),
                              _graph(base / "meta/ontology/entity_relations.yaml"))
    except (OSError, TypeError, ValueError, KeyError, AttributeError, PublishError):
        live = None
    return published, live


def verify_legacy_view_matches_published(base_dir):
    try:
        published, live = _legacy_views(Path(base_dir))
        return "matched" if published == live else "diverged"
    except (PublishError, OSError):
        return "publish_corrupt"


def project_conflicts(base, effective):
    """RF-05 already checked confirmation and live eligibility. Intersect with G1."""
    published, live = _legacy_views(base)
    if live is None:
        return []
    result = []
    for row in effective:
        a, b = row["doc_a"], row["doc_b"]
        key = _pair_key(a, b)
        if (key in published["pairs"] and key in live["pairs"]
                and published["pairs"][key] == live["pairs"][key] == row["pair_evidence_hash"]
                and all(published["documents"][d] == live["documents"][d] for d in (a, b))):
            result.append(row)
    return result
