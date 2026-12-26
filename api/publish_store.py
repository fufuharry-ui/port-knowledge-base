"""Immutable objects, strict migration inventory and permanent allocation proofs."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re
import stat
from api.compile_transactions import PUBLIC_DOC_ERROR_CODES
from pathlib import Path, PureWindowsPath, PurePosixPath
import shutil

import yaml

from api import compile_transactions as v1, durable_fs as fs
from api.publish_binding import (
    PublishError, digest_ok, entries, local_binding, parse_yaml, present, read, require, token,
    CLEANUP_INTENT, INTENT, STAGING_INTENT, classify_v2_evidence, evaluate_library_mode,
    validate_v2_transaction_dir,
)
from api.runtime_guard import load_compile_runtime_config, redirected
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
    seed_obj = parse_yaml(seed)
    tree = ontology_tree(seed_obj, nodes)
    extracts = [(doc, parse_yaml(artifacts["ontology.yaml"])["ontology_nodes"])
                for doc, artifacts in derived.items()]
    _prove_legacy_rebuild(seed_obj, extracts, tree)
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


ROW_KEYS_V2_LEGACY = frozenset(ROW_KEYS)
ROW_KEYS_V2_EXT = ROW_KEYS_V2_LEGACY | {
    "doc_id", "base_generation_id", "base_generation_sha256", "reserved_generation_id",
    "reserved_doc_version_id", "reserved_compile_id", "reservation_watermark", "error_code"}
PROCESS_KINDS = frozenset({"upload", "recompile", "new_version"})
PUBLIC_CODES = PUBLIC_DOC_ERROR_CODES | {"legacy_rollback", "invalid_ontology"}
RESERVATIONS = "id_reservations.jsonl"


ACCEPTED_KINDS = {"upload", "recompile", "new_version", "delete"}
JOB_SEQ_RE = re.compile(r"^j([0-9]{12})_[0-9a-f]{16}$")
JOB_SEQ_RESERVED_PREFIX_RE = re.compile(r"^j[0-9]+_")
MAX_JOB_SEQ = 999_999_999_999


def parsed_job_seq(job_id: str) -> int:
    match = JOB_SEQ_RE.fullmatch(job_id)
    return int(match[1]) if match else 0


def verify_job_identity(job, kind, *, legacy=False):
    require(isinstance(job, str), "invalid_job_id")
    seq = parsed_job_seq(job)
    require(seq or not JOB_SEQ_RESERVED_PREFIX_RE.match(job), "invalid_sequenced_job_id")
    if legacy:
        require(not seq, "legacy_sequenced_job_id")
        require(kind != "new_version", "legacy_new_version")
    require(kind != "new_version" or seq, "new_version_requires_sequenced_job_id")


def number(value, prefix):
    require(isinstance(value, str) and re.fullmatch(prefix + r"[1-9][0-9]*", value),
            "invalid_version")
    return int(value[1:])


def reservation_line(row):
    item = {k: row[k] for k in ("job_id", "kind", "doc_id")}
    for key in ("generation_id", "doc_version_id", "compile_id"):
        item[key] = row["reserved_" + key]
    return (json.dumps(item, separators=(",", ":")) + "\n").encode()


def checked_prefix(data, wm):
    require(isinstance(wm, dict) and all(type(wm.get(k)) is int and wm[k] >= 0
                                        for k in ("bytes_len", "line_count")), "invalid_watermark")
    prefix = data[:wm["bytes_len"]]
    require(watermark(prefix) == wm and (not prefix or prefix.endswith(b"\n")), "invalid_prefix")
    return prefix


def reservation_previous(data, row):
    prefix = checked_prefix(data, row["reservation_watermark"])
    line = reservation_line(row)
    require(prefix.endswith(line), "reservation_tail")
    prev = prefix[:-len(line)]
    require((not prev or prev.endswith(b"\n")) and
            prev.count(b"\n") + 1 == row["reservation_watermark"]["line_count"], "reservation_tail")
    return prev


def reservation_bytes(root):
    path = safe_path(root, RESERVATIONS)
    return path.read_bytes() if present(path) else b""


def _reservation_order(rows, full):
    def physical(r):
        return (r["reservation_watermark"]["bytes_len"], r["ledger_watermark"]["bytes_len"],
                r["reserved_generation_id"] is None, not r["allocated_ids"], r["job_id"])

    if not full:
        return sorted(rows, key=lambda r: (r["reservation_watermark"]["bytes_len"],
                                          r["reserved_generation_id"] is None, r["job_id"]))
    legacy, sequenced = [], {}
    for r in rows:
        seq = parsed_job_seq(r["job_id"])
        if not seq:
            require(r["kind"] != "new_version", "legacy_new_version")
            legacy.append(r)
        else:
            require(seq not in sequenced, "duplicate_sequence")
            sequenced[seq] = r
    if legacy and sequenced:
        for key in ("reservation_watermark", "ledger_watermark"):
            require(max(r[key]["bytes_len"] for r in legacy) <=
                    min(r[key]["bytes_len"] for r in sequenced.values()), "legacy_after_sequence")
    return sorted(legacy, key=physical) + [sequenced[i] for i in sorted(sequenced)]


def prove_reservations(data, rows, original, *, history=None, root=None, ledger=None,
                       base_alloc_end=0, base_allocated_ids=None):
    # Diagnose lost or misattributed physical tails before logical order errors.
    for r in rows:
        if not data:
            require(r["reservation_watermark"] == watermark(b"") and r["reserved_generation_id"] is None,
                    "reservation_ledger_missing")
        elif r["reserved_generation_id"] is not None:
            reservation_previous(data, r)
    jobs, generations = set(), {1}
    versions = {d: number(m["doc_version_id"], "V") for d, m in original.items()}
    compiles = {d: number(m["compile_id"], "C") if "compile_id" in m else 0
                for d, m in original.items()}
    full = history is not None
    require(all((x is not None) == full for x in (root, ledger, base_allocated_ids)), "proof_context")
    cursor = end = 0
    if full:
        docs = [generation(root, h)["documents"] for h in history]
        alloc_end = base_alloc_end
        allocated = set(base_allocated_ids)
    for r in _reservation_order(rows, full):
        job, doc, kind = r["job_id"], r["doc_id"], r["kind"]
        require(token(job) and kind in ACCEPTED_KINDS, "invalid_reservation")
        if full:
            h = history[cursor]
            require((r["base_generation_id"], r["base_generation_sha256"]) ==
                    (h["generation_id"], h["generation_sha256"]), "wrong_base")
            current = docs[cursor]
            if kind == "upload":
                require(doc not in allocated and doc not in current, "doc_id_reused")
            else:
                require(doc in allocated and doc in current and current[doc]["status"] != "deleted",
                        "document_missing")
            suffix = ledger_bytes(r["allocated_ids"])
            mark = r["ledger_watermark"]
            require(mark["bytes_len"] == alloc_end + len(suffix) and
                    checked_prefix(ledger, mark) == ledger[:alloc_end] + suffix, "allocation_boundary")
            alloc_end += len(suffix)
            allocated.update(r["allocated_ids"])
        wm = r["reservation_watermark"]
        v, c = r["reserved_doc_version_id"], r["reserved_compile_id"]
        if r["reserved_generation_id"] is None:
            require((not full and "state" not in r or r["state"] == "ROLLED_BACK")
                    and v is c is None, "missing_reservation")
            checked_prefix(data, wm)
            require(not full or wm["bytes_len"] == end, "reservation_boundary")
            continue
        require(len(reservation_previous(data, r)) == end and job not in jobs, "reservation_chain")
        jobs.add(job)
        end = wm["bytes_len"]
        gen = number(r["reserved_generation_id"], "G")
        require(gen > max(generations), "generation_reused")
        generations.add(gen)
        if kind == "delete":
            require(v is c is None, "delete_reservation")
        else:
            v, c = number(v, "V"), number(c, "C")
            if kind == "upload":
                require(doc not in versions and v == c == 1, "upload_reservation")
            else:
                require(doc in versions and c > compiles[doc], "compile_reused")
                if kind == "new_version":
                    require(v > versions[doc], "version_reused")
                else:
                    require(v <= versions[doc] and (not full or
                            v == number(current[doc]["doc_version_id"], "V")), "wrong_version")
            if kind != "recompile":
                versions[doc] = v
            compiles[doc] = c
        if full:
            committed = cursor + 1 < len(history) and history[cursor + 1]["job_id"] == job
            require(r["state"] == ("COMMITTED" if committed else "ROLLED_BACK"), "history_order")
            if committed:
                cursor += 1
    require(end == len(data) and all(r["job_id"] not in jobs for r in rows
                                    if r["reserved_generation_id"] is None), "reservation_tail")
    if full:
        require(alloc_end == len(ledger) and cursor == len(history) - 1 and
                allocated == {json.loads(line)["doc_id"] for line in ledger.splitlines()}, "proof_tail")


def _verify_registry(root, ledger):
    ids = read(root / "id_registry.yaml")
    require(set(ids) == {"ids"} and ledger_bytes(ids["ids"]) == ledger, "registry_damage")
    return ids["ids"]


def public_error_allowed(kind, error_code):
    return (isinstance(error_code, str) and error_code in PUBLIC_CODES
            and (error_code != "invalid_ontology" or kind in PROCESS_KINDS))


def check_row(row, library, ledger):
    if isinstance(row, dict):
        verify_job_identity(row.get("job_id"), row.get("kind"), legacy=set(row) == ROW_KEYS_V2_LEGACY)
    require(isinstance(row, dict) and set(row) in (ROW_KEYS_V2_LEGACY, ROW_KEYS_V2_EXT) and
            type(row["schema_version"]) is int and row["schema_version"] == 2
            and row["library_id"] == library and token(row["job_id"])
            and row["kind"] in KINDS, "invalid_receipt")
    if set(row) == ROW_KEYS_V2_EXT:
        require(row["kind"] in ACCEPTED_KINDS and token(row["doc_id"])
                and number(row["base_generation_id"], "G") and digest_ok(row["base_generation_sha256"]))
        if row["reserved_generation_id"] is not None:
            require(number(row["reserved_generation_id"], "G") > number(row["base_generation_id"], "G"))
            if row["kind"] == "delete":
                require(row["reserved_compile_id"] is row["reserved_doc_version_id"] is None)
            else:
                number(row["reserved_doc_version_id"], "V")
                number(row["reserved_compile_id"], "C")
        require(row["allocated_ids"] == ([row["doc_id"]] if row["kind"] == "upload" and
                (row["reserved_generation_id"] or row["allocated_ids"]) else []), "allocation_kind")
        if row["state"] == "COMMITTED":
            require(row["error_code"] is None and row["generation_id"] == row["reserved_generation_id"])
        else:
            require(public_error_allowed(row["kind"], row["error_code"]), "private_error")
    else:
        require(row["kind"] == "bootstrap" and row["generation_id"] == "G1"
                or row["state"] == "ROLLED_BACK", "legacy_commit")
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
    require(set(marker) == {"library_id", "job_id", "claim_slot"} and marker.get("library_id") == library and marker.get("job_id") == row["job_id"]
            and token(marker.get("claim_slot")), "owner_mismatch")
    docs = gen["documents"]
    require(isinstance(docs, dict) and docs.keys() <= set(registry), "unknown_id")
    expected = set()
    for doc, meta in docs.items():
        version = meta["doc_version_id"]
        require(token(doc) and token(version) and meta["status"] in
                ("compiled", "legacy_raw", "legacy_error", "deleted"))
        keys = {"doc_version_id", "original_present", "status"}
        if meta["status"] == "compiled":
            keys.add("compile_id")
            number(meta["compile_id"], "C")
        require(set(meta) == keys and type(meta["original_present"]) is bool and number(version, "V")
                and (gen_id != "G1" or version == "V1" and meta["status"] != "deleted" and meta.get("compile_id", "C1") == "C1"),
                "document_schema")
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
    files = {"index.yaml", "global_ontology.yaml", "knowledge_graph.yaml", "entity_relations.yaml"}
    keys = {"schema_version", "library_id", "job_id", "generation_id", "seed_sha256",
            "documents", "objects", "files"}
    if gen_id == "G1":
        files.add("legacy_view_identity.yaml")
    else:
        for key in ("base_generation_id", "base_generation_sha256"):
            keys.add(key)
            require(gen[key] == row[key], "wrong_base")
    require(set(gen) == keys and set(gen["files"]) == files, "generation_schema")
    active = {k: v["compile_id"] for k, v in docs.items() if v["status"] == "compiled"}
    require(_by_id(read(folder / "index.yaml")["documents"]).keys() == active.keys(), "index_set")
    for target, hashes in gen["objects"].items():
        require(".owner.yaml" in hashes, "missing_owner")
        kind, name, *_ = target.split("/")
        if kind == "versions":
            require("meta.yaml" in hashes and ("original" in hashes) == docs[name]["original_present"]
                    and ("raw.txt" in hashes or docs[name]["status"] in ("legacy_error", "deleted"))
                    and set(hashes) <= {".owner.yaml", "meta.yaml", "original", "raw.txt"}, "version_schema")
        else:
            require(set(hashes) - {"relations.yaml"} == {".owner.yaml", "summary.yaml", "ontology.yaml"},
                    "derived_schema")
    if gen_id == "G1":
        _verify_g1_ontology(root, row["seed_sha256"], docs, read(folder / "global_ontology.yaml"))
    else:
        for entity, name in enumerate(("knowledge_graph.yaml", "entity_relations.yaml")):
            edges = read(folder / name)["edges"]
            require(normalize_edges(edges, docs, entity) == edges, "invalid_contribution")
    return expected | {f"generations/{gen_id}"}


def normalize_edges(edges, docs, entity, *, legacy=False, fresh=False):
    active = {k: v["compile_id"] for k, v in docs.items() if v["status"] == "compiled"}
    require(isinstance(edges, list))
    result = []
    for edge in edges:
        require(isinstance(edge, dict) and all(isinstance(edge.get(k), str) and edge[k].strip()
                                              for k in ("source", "target")), "invalid_edge")
        keys = {"doc_compile_id": "doc_id"} if entity else {
            "source_compile_id": "source", "target_compile_id": "target"}
        if legacy and any(edge.get(k) not in active for k in keys.values()):
            continue
        require(all(edge.get(k) in active for k in keys.values()), "invalid_endpoint")
        confidence = edge.get("confidence", 1.0 if legacy else None)
        require(type(confidence) in (int, float) and 0 <= confidence <= 1 and math.isfinite(confidence)
                and all(isinstance(edge[k], str) for k in ("evidence", "created_at", "type") if k in edge),
                "invalid_edge")
        bound = {k: active[edge[v]] for k, v in keys.items()}
        require(legacy or fresh or all(edge.get(k) == v for k, v in bound.items()), "stale_edge")
        result.append(dict(edge, confidence=confidence, **bound))
    return result


def generation(root, row):
    return read(safe_path(root, "generations/" + row["generation_id"] + "/generation.yaml"))


def verify_delta(root, previous, row, *, g1_objects=None):
    require(row["base_generation_id"] == previous["generation_id"]
            and row["base_generation_sha256"] == previous["generation_sha256"]
            and row["seed_sha256"] == previous["seed_sha256"], "wrong_base")
    before = generation(root, previous)
    after = generation(root, row)
    old, new = before["documents"].copy(), after["documents"].copy()
    doc = row["doc_id"]
    left, right = old.pop(doc, None), new.pop(doc, None)
    require(old == new and right and (not left or left["status"] != "deleted"), "other_document_changed")
    if row["kind"] == "delete":
        require(left and right == dict({k:v for k,v in left.items() if k != "compile_id"},
                                       status="deleted"), "delete_delta")
    elif row["kind"] in {"upload", "new_version"}:
        version = row["reserved_doc_version_id"]
        if row["kind"] == "upload":
            require(left is None and row["allocated_ids"] == [doc] and version == "V1", "upload_delta")
        else:
            require(left and number(version, "V") > number(left["doc_version_id"], "V"), "version_delta")
            require(f"versions/{doc}/{left['doc_version_id']}" not in after["objects"], "stale_version")
        require(right == dict(status="compiled", original_present=True, doc_version_id=version,
                              compile_id=row["reserved_compile_id"]), "compile_delta")
        require(set(after["objects"][f"versions/{doc}/{version}"]) ==
                {".owner.yaml", "original", "raw.txt", "meta.yaml"}, "version_schema")
    else:
        require(left and right == dict(left, status="compiled", compile_id=row["reserved_compile_id"])
                and right["doc_version_id"] == row["reserved_doc_version_id"]
                and left.get("compile_id") != right["compile_id"], "compile_delta")
    base_path = root / "generations" / previous["generation_id"]
    next_path = root / "generations" / row["generation_id"]
    old_index = _by_id(read(base_path / "index.yaml")["documents"])
    new_index = _by_id(read(next_path / "index.yaml")["documents"])
    if row["kind"] != "delete":
        folder = safe_path(root, f"versions/{doc}/{right['doc_version_id']}")
        meta = read(folder / "meta.yaml")
        require(meta["id"] == doc, "version_identity")
        if row["kind"] in {"upload", "new_version"}:
            require(new_index[doc].get("file_hash") == meta.get("file_hash") ==
                    "sha256:" + sha((folder / "original").read_bytes()), "index_hash_mismatch")
            require((folder / "raw.txt").read_bytes().decode("utf8").strip(), "empty_raw")
        else:
            require(new_index[doc].get("file_hash", meta["file_hash"]) == meta["file_hash"],
                    "index_hash_mismatch")
    for key in old.keys() & old_index.keys():
        require(dict(old_index[key], **old[key]) == new_index[key], "unrelated_index_change")
    for key, item in new_index.items():
        require(all(item.get(k) == v for k,v in after["documents"][key].items()), "index_identity")
    for entity, name in enumerate(("knowledge_graph.yaml", "entity_relations.yaml")):
        source = normalize_edges(read(base_path / name)["edges"], before["documents"], entity,
                                 legacy=previous["generation_id"] == "G1")
        edges = read(next_path / name)["edges"]
        if entity:
            retained = [e for e in source if e["doc_id"] != doc]
            unchanged = [e for e in edges if e["doc_id"] != doc]
        else:
            retained = [e for e in source if doc not in (e["source"], e["target"])]
            unchanged = [e for e in edges if e["source"] != doc]
        require(retained == unchanged, "edge_inheritance")
    tree = rebuild_active_ontology(root, row["seed_sha256"], after["documents"],
                                   read(base_path / "global_ontology.yaml"), g1_objects=g1_objects)
    require(read(next_path / "global_ontology.yaml") == tree, "ontology_mismatch")
    for obj in before["objects"].keys() & after["objects"].keys():
        require(before["objects"][obj] == after["objects"][obj], "object_changed")
    for obj in after["objects"].keys() - before["objects"].keys():
        require(read(safe_path(root, obj + "/.owner.yaml"))["job_id"] == row["job_id"], "wrong_owner")


def history_rows(root):
    path = safe_path(root, "applied_history.yaml")
    rows = parse_yaml(path.read_bytes())
    require(isinstance(rows, list) and rows, "invalid_history")
    return rows


def _verify_static(base, pending=None, allowed_tmp=(), *, ahead=None, registry_behind=None,
                   active_job=None, strict_accepted=False):
    root = base / PUB
    require(present(root) and not redirected(base / "meta"))
    library = local_binding(base)["library_id"]
    ledger = safe_path(root, "id_allocations.jsonl").read_bytes()
    if registry_behind is None:
        ids = _verify_registry(root, ledger)
    else:
        ids = _verify_registry(root, registry_behind) + pending["allocated_ids"]
        require(ledger_bytes(ids) == ledger, "registry_damage")
    history = history_rows(root)
    current = read(root / "current.yaml")
    check_row(current, library, ledger)
    if ahead is not None:
        require(current in (history[-1], ahead) and ahead not in history, "current_history_mismatch")
        history.append(ahead)
    else:
        require(history[-1] == current, "current_history_mismatch")
    accepted = {}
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
                verify_job_identity(p.stem, data.get("kind"))
                accepted[p.stem] = data.get("kind")
                require(set(data) == {"job_id", "kind", "state", "library_id", "schema_version"}
                        and data.get("state") == "ACCEPTED" and data.get("kind") in ACCEPTED_KINDS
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
        verified = verify_generation(root, row, ids)
        if i == 0:
            g1_objects = {target for target in verified if target.startswith("derived/")}
        else:
            verify_delta(root, history[i-1], row, g1_objects=g1_objects)
        generations.add(row["generation_id"])
        commits[row["job_id"]] = row
        last = size
    require({job: r for job, r in permanent.items() if r["state"] == "COMMITTED"}
            == commits, "terminal_history_mismatch")
    rows = list(permanent.values())
    prove_allocations(ledger, rows + history, ids)
    require(sum(len(r["allocated_ids"]) for r in rows) == len(ids), "duplicate_allocation")
    extended = [r for r in rows if set(r) == ROW_KEYS_V2_EXT]
    seen = set()
    for job in accepted.keys() | permanent.keys() | commits.keys():
        seq = parsed_job_seq(job)
        if seq:
            require(seq not in seen, "duplicate_sequence")
            seen.add(seq)
    for job, kind in accepted.items():
        if job in permanent:
            require(permanent[job]["kind"] == kind, "acceptance_kind_mismatch")
        if active_job is not None and active_job[0] == job:
            require(active_job[1] == kind, "acceptance_kind_mismatch")
        if strict_accepted:
            require(job in permanent or active_job == (job, kind), "orphan_acceptance")
    base_end = max(r["ledger_watermark"]["bytes_len"] for r in rows if set(r) == ROW_KEYS_V2_LEGACY)
    prove_reservations(reservation_bytes(root), extended, generation(root, history[0])["documents"],
                       history=history, root=root, ledger=ledger, base_alloc_end=base_end,
                       base_allocated_ids={json.loads(line)["doc_id"] for line in ledger[:base_end].splitlines()})
    return current


def verify_static(base, *, pending=None, allowed_tmp=(), **kwargs):
    try:
        return _verify_static(base, pending, allowed_tmp, **kwargs)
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


_LEGACY_EMPTY_CHILDREN_TYPES = (dict, str, set, bytes, tuple, frozenset, bytearray)


def _parse_ontology_node(node, container, *, err_code="invalid_ontology",
                         allow_none_definition=False, allow_legacy_compat=False):
    require(isinstance(node, dict), err_code)
    term = node.get("term")
    raw_parent = node.get("parent", container)
    definition = node.get("definition", "")
    raw_children = node.get("children", [])
    parent_ok = raw_parent is None or isinstance(raw_parent, str) or (allow_legacy_compat and not raw_parent)
    children_ok = isinstance(raw_children, list) or (
        allow_legacy_compat and isinstance(raw_children, _LEGACY_EMPTY_CHILDREN_TYPES)
        and len(raw_children) == 0)
    if definition is None and allow_none_definition:
        definition = ""
    require(isinstance(term, str) and term.strip() and parent_ok and children_ok
            and isinstance(definition, str), err_code)
    parent = raw_parent or None
    require(container is None or parent == container, err_code)
    return term, parent, definition, raw_children or []


def _walk_ontology(rows, *, err_code="invalid_ontology", **options):
    require(isinstance(rows, list), err_code)
    seen = set()
    stack = [(row, None) for row in rows]
    while stack:
        row, container = stack.pop()
        require(id(row) not in seen, err_code)
        seen.add(id(row))
        term, parent, definition, children = _parse_ontology_node(
            row, container, err_code=err_code, **options)
        yield row, term, parent, definition
        stack.extend((child, term) for child in children)


def _merge_ontology_term(terms, term, parent, definition):
    old = terms.get(term)
    if old is not None:
        require(old["parent"] == parent and (not definition or not old["definition"]
                or old["definition"] == definition), "conflicting_term")
        definition = definition or old["definition"]
    terms[term] = dict(term=term, parent=parent, definition=definition)


def _rebuild_ontology_from_sources(
    seed_tree, doc_extracts, previous_tree, *, strict_sources=None, strict_seed=False,
    strict_grandparent_docs=None, superseded_hints=None,
    allow_ancestor_materialization=True, allow_empty_def_upgrade=True,
):
    """Definitions belong to sources. Only later generations may inherit ancestor paths."""
    strict_docs = set(strict_sources or ())
    gp_strict = strict_docs if strict_grandparent_docs is None else set(strict_grandparent_docs)
    parents = {}
    if allow_ancestor_materialization:
        for _, name, parent, _ in _walk_ontology(
                previous_tree.get("ontology_tree"), allow_legacy_compat=True):
            require(parents.setdefault(name, parent) == parent, "conflicting_term")

    terms, required, provenance = {}, {}, set()
    superseded_set = set()

    def merge(term, parent, definition):
        old = terms.get(term)
        if old is not None and not allow_empty_def_upgrade:
            require(old["parent"] == parent and old["definition"] == definition, "conflicting_term")
        else:
            _merge_ontology_term(terms, term, parent, definition)
        provenance.add(term)

    # A document literally named "seed" must never change seed validation.
    for node, term, parent, definition in _walk_ontology(
            seed_tree.get("ontology_tree"), allow_legacy_compat=not strict_seed):
        merge(term, parent, definition)
        grand = node.get("grandparent")
        if grand is not None:
            require(parent and isinstance(grand, str) and grand.strip()
                    and required.setdefault(parent, grand) == grand, "grandparent_conflict")
    seed_terms = {t: dict(value) for t, value in terms.items()}

    for doc, rows in doc_extracts:
        parsed = list(_walk_ontology(rows, allow_legacy_compat=doc not in strict_docs))
        doc_own_terms = {term for _, term, _, _ in parsed}
        doc_parent_gp = {}
        for node, term, parent, definition in parsed:
            merge(term, parent, definition)
            grand = node.get("grandparent")
            if grand is None:
                continue
            require(parent and isinstance(grand, str) and grand.strip(), "grandparent_conflict")
            require(doc_parent_gp.setdefault(parent, grand) == grand, "grandparent_conflict")
            if doc not in gp_strict and parent in seed_terms and parent not in doc_own_terms:
                if seed_terms[parent]["parent"] != grand:
                    superseded_set.add((doc, term, parent, grand))
            else:
                require(required.setdefault(parent, grand) == grand, "grandparent_conflict")

    pending = [value["parent"] for value in terms.values()]
    while pending:
        name = pending.pop()
        if not name or name in provenance:
            continue
        require(allow_ancestor_materialization and (name in parents or name in required),
                "dangling_parent")
        parent = parents.get(name, required.get(name))
        provenance.add(name)
        terms[name] = dict(term=name, parent=parent, definition="")
        pending.append(parent)
    for term, grand in required.items():
        require(terms[term]["parent"] == grand, "grandparent_conflict")
    result = ontology_tree({"ontology_tree": []}, [list(terms.values())])
    if superseded_hints is not None:
        superseded_hints[:] = [
            dict(doc_id=d, term=t, parent=p, declared_grandparent=g,
                 authoritative_parent=seed_terms[p]["parent"])
            for d, t, p, g in sorted(superseded_set)
        ]
    return result


def _compiled_extracts(root, docs):
    sources = []
    for doc, d in docs.items():
        if d["status"] == "compiled":
            rel = f"derived/{doc}/{d['doc_version_id']}/{d['compile_id']}/ontology.yaml"
            extract = read(safe_path(root, rel))
            require(extract.get("doc_id") == doc and isinstance(extract.get("ontology_nodes"), list),
                    "invalid_ontology")
            sources.append((doc, extract["ontology_nodes"]))
    return sources


def _verify_g1_ontology(root, seed_hash, docs, g1_ont):
    seed = read(safe_path(root, f"seeds/{seed_hash}.yaml"))
    extracts = _compiled_extracts(root, docs)
    rebuilt = _rebuild_ontology_from_sources(
        seed, extracts, {"ontology_tree": []}, strict_sources=None, strict_seed=False,
        strict_grandparent_docs=set(), allow_ancestor_materialization=False,
        allow_empty_def_upgrade=False)
    require(rebuilt == g1_ont, "ontology_mismatch")


def _g1_migrated_docs(root, docs, *, g1_objects=None):
    """Match the entire immutable artifact path. A later compile loses legacy status."""
    if g1_objects is None:
        if not present(root / "applied_history.yaml"):
            return set()
        g1_row = history_rows(root)[0]
        require(g1_row["kind"] == "bootstrap" and g1_row["generation_id"] == "G1", "invalid_history")
        g1_objects = generation(root, g1_row)["objects"]
    return {doc for doc, d in docs.items() if d["status"] == "compiled"
            and f"derived/{doc}/{d['doc_version_id']}/{d['compile_id']}" in g1_objects}


def rebuild_active_ontology(root, seed_hash, docs, previous, *, strict_docs=None,
                            superseded_hints=None, g1_objects=None):
    seed = read(safe_path(root, f"seeds/{seed_hash}.yaml"))
    sources = _compiled_extracts(root, docs)
    compiled_docs = {doc for doc, _ in sources}
    g1_docs = _g1_migrated_docs(root, docs, g1_objects=g1_objects)
    gp_strict = (compiled_docs - g1_docs) | set(strict_docs or ())
    return _rebuild_ontology_from_sources(
        seed, sources, previous, strict_sources=strict_docs, strict_seed=False,
        strict_grandparent_docs=gp_strict, superseded_hints=superseded_hints,
        allow_ancestor_materialization=True, allow_empty_def_upgrade=True)


def _validate_index_searchable_fields(index: dict):
    require(isinstance(index, dict) and isinstance(index.get("documents", []), list), "invalid_index")
    for d in index.get("documents", []):
        require(isinstance(d, dict), "invalid_index")
        terms = d.get("ontology_terms", [])
        require(isinstance(terms, list) and all(isinstance(t, str) for t in terms)
                and all(isinstance(d.get(k, ""), str) for k in ("abstract_short", "text"))
                and all(d.get(k) is None or isinstance(d[k], str) for k in ("abstract", "title")),
                "invalid_index")


def _validate_summary_searchable_fields(summary: dict):
    require(isinstance(summary, dict) and isinstance(summary.get("abstract"), str), "invalid_summary")
    sections = summary.get("sections")
    if sections is not None:
        require(isinstance(sections, list), "invalid_summary")
        for section in sections:
            require(isinstance(section, dict) and isinstance(section.get("title"), str)
                    and (section.get("page_range") is None or isinstance(section["page_range"], str)),
                    "invalid_summary")


def _check_base_and_ancestors(base):
    base = Path(base).absolute()
    for path in (*reversed(base.parents), base):
        require(not redirected(path), "redirected_legacy_path")
        require(path.is_dir(), "invalid_base_dir")


def audit_v2_ontology_history(base: Path) -> dict:
    """Read only. Never run recovery, acquire locks or probe the transaction directory."""
    from api.publish_reader import PublishedSnapshotReader

    _check_base_and_ancestors(base)
    cfg = load_compile_runtime_config(base)
    validate_v2_transaction_dir(base, cfg.transaction_dir)
    ev = classify_v2_evidence(base, cfg)
    require(ev.mode == "v2_active", "not_v2_active")
    require(not ev.folders and not ev.staging and not ev.probes and ev.cleanup is None
            and not entries(cfg.upload_intake_dir), "pending_recovery")
    verify_static(base, strict_accepted=True)
    snap = PublishedSnapshotReader(base, cfg).load()
    root = base / PUB
    hints = []
    rebuilt = rebuild_active_ontology(root, snap.row["seed_sha256"], snap.documents, snap.ontology,
                                      superseded_hints=hints)
    require(rebuilt == snap.ontology, "ontology_mismatch")
    _validate_index_searchable_fields(snap.index)
    for summary in snap.summaries.values():
        _validate_summary_searchable_fields(summary)

    # Count each immutable artifact once even if carried across many generations.
    artifacts = {}
    for entry in history_rows(root):
        artifacts[f"seeds/{entry['seed_sha256']}.yaml"] = "ontology_tree"
        for name in generation(root, entry)["objects"]:
            if name.startswith("derived/"):
                artifacts[name + "/ontology.yaml"] = "ontology_nodes"
    report = dict(status="ok", generation_id=snap.row["generation_id"],
                  superseded_grandparent_hint_count=len(hints),
                  superseded_grandparent_docs=sorted({hint["doc_id"] for hint in hints}),
                  legacy_falsy_parent_count=0, legacy_falsy_parent_artifacts=[],
                  legacy_nonlist_empty_children_count=0, legacy_nonlist_empty_children_artifacts=[],
                  unverified_checks=["library_lock_acquisition", "transaction_dir_durability_probe",
                                     "running_process_orphans", "deep_cleanup_target_verification"])
    for name, field in sorted(artifacts.items()):
        rows = read(safe_path(root, name)).get(field)
        counts = {"legacy_falsy_parent": 0, "legacy_nonlist_empty_children": 0}
        for row, *_ in _walk_ontology(rows, allow_legacy_compat=True):
            if row.get("parent") is not None and not isinstance(row["parent"], str):
                counts["legacy_falsy_parent"] += 1
            if not isinstance(row.get("children", []), list):
                counts["legacy_nonlist_empty_children"] += 1
        for key, count in counts.items():
            if count:
                report[key + "_count"] += count
                report[key + "_artifacts"].append(name)
    return report


def _assert_isolated_regular_file(path):
    require(not redirected(path), "unsafe_legacy_file")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_legacy_file")


def _read_isolated_legacy_yaml(path):
    _assert_isolated_regular_file(path)
    return read(path)


def _legacy_metadata_paths(base):
    yield from sorted((base / "raw").glob("*.meta.yaml"))
    yield from sorted((base / "meta/ontology").glob("*.ontology.yaml"))
    for name in ("wiki/index.yaml", "meta/ontology/global_ontology.yaml"):
        yield base / name


def _check_legacy_redirects(base, *, full=False):
    _check_base_and_ancestors(base)
    for folder in (".runtime", "raw", "wiki", "meta", "meta/ontology"):
        require(not redirected(base / folder), "redirected_legacy_path")
    if not full:
        for path in _legacy_metadata_paths(base):
            require(not redirected(path), "redirected_legacy_path")
        return
    # Inspect a directory before enumerating it. In particular, never descend
    # into a junction below originals or let a redirected .env reach the loader.
    pending = [base / name for name in (".env", "raw", "wiki", "meta/ontology",
                                         "meta/relations", "originals")]
    files = []
    while pending:
        path = pending.pop()
        require(not redirected(path), "redirected_legacy_path")
        if path.is_dir():
            pending.extend(path.iterdir())
        elif path.exists():
            files.append(path)
    for path in files:
        _assert_isolated_regular_file(path)


def _check_legacy_metadata_identities(base):
    for path in _legacy_metadata_paths(base):
        if present(path):
            _assert_isolated_regular_file(path)


def _collect_legacy_ontology_structure(base):
    statuses = {}
    for path in sorted((base / "raw").glob("*.meta.yaml")):
        meta = _read_isolated_legacy_yaml(path)
        doc, status = meta.get("id"), meta.get("status")
        require(token(doc) and doc + ".meta.yaml" == path.name and doc not in statuses, "invalid_meta_id")
        require(status != "compiling", "bootstrap_blocked")
        require(status in ("compiled", "raw", "error"), "invalid_meta_status")
        statuses[doc] = status
    path = base / "wiki/index.yaml"
    index = _read_isolated_legacy_yaml(path) if present(path) else {"documents": []}
    _validate_index_searchable_fields(index)
    active = _by_id(index.get("documents"))
    require(active.keys() <= statuses.keys(), "index_doc_missing_meta")
    require(all(statuses[doc] == "compiled" for doc in active), "index_meta_status_conflict")
    require(all(doc in active for doc, status in statuses.items() if status == "compiled"),
            "compiled_missing_index")
    terms, parents, extracts = {}, [], []
    for doc in sorted(active):
        path = base / "meta/ontology" / (doc + ".ontology.yaml")
        require(present(path), "invalid_ontology")
        data = _read_isolated_legacy_yaml(path)
        require(data.get("doc_id") == doc, "artifact_id_conflict")
        rows = data.get("ontology_nodes")
        extracts.append((doc, rows))
        for _, term, parent, definition in _walk_ontology(rows):
            _merge_ontology_term(terms, term, parent, definition)
            if parent:
                parents.append(parent)
    missing = [name for name in parents if name not in terms]
    return dict(terms=terms, extracts=extracts, missing=missing)


def _load_legacy_global_ontology(path):
    _assert_isolated_regular_file(path)
    raw_bytes = path.read_bytes()
    digest = sha(raw_bytes)
    data = parse_yaml(raw_bytes)
    code = "invalid_legacy_global_ontology"
    require(isinstance(data, dict), code)
    terms, required = {}, {}
    for node, term, parent, definition in _walk_ontology(
            data.get("ontology_tree"), err_code=code, allow_none_definition=True):
        _merge_ontology_term(terms, term, parent, definition)
        grand = node.get("grandparent")
        if grand is not None:
            require(parent and isinstance(grand, str) and grand.strip()
                    and required.setdefault(parent, grand) == grand, code)
    for parent, grand in required.items():
        require(parent in terms and terms[parent]["parent"] == grand, code)
    return terms, digest


def _flatten_legacy_global_ontology(path):
    return _load_legacy_global_ontology(path)[0]


def _prove_legacy_rebuild(seed, extracts, tree):
    hints = []
    rebuilt = _rebuild_ontology_from_sources(
        seed, extracts, {"ontology_tree": []}, strict_sources={doc for doc, _ in extracts},
        strict_seed=True, strict_grandparent_docs=set(), superseded_hints=hints,
        allow_ancestor_materialization=False, allow_empty_def_upgrade=False)
    require(rebuilt == tree, "ontology_mismatch")
    return hints


def _build_minimal_legacy_seed(base, structure):
    global_path = base / "meta/ontology/global_ontology.yaml"
    global_present = present(global_path)
    global_nodes, global_sha = _load_legacy_global_ontology(global_path) if global_present else ({}, None)
    doc_terms = structure["terms"]
    missing = structure["missing"]
    pending = sorted(set(missing))
    seed_terms, shared = {}, []
    while pending:
        name = pending.pop()
        if not name or name in seed_terms:
            continue
        require(name in global_nodes, "dangling_parent")
        ancestor = global_nodes[name]
        if name in doc_terms:
            owned = doc_terms[name]
            require(ancestor["parent"] == owned["parent"]
                    and ancestor["definition"] in ("", owned["definition"]), "conflicting_term")
            ancestor = owned
            shared.append(name)
        seed_terms[name] = ancestor
        pending.append(ancestor["parent"])

    seed = ontology_tree({"ontology_tree": []}, [list(seed_terms.values())])
    extracts = structure["extracts"]
    tree = ontology_tree(seed, [rows for _, rows in extracts])
    hints = _prove_legacy_rebuild(seed, extracts, tree)
    report = dict(status="ok", compiled_documents=len(extracts), seed_nodes=len(seed_terms),
                  superseded_grandparent_hints=hints,
                  superseded_grandparent_hint_count=len(hints),
                  superseded_grandparent_docs=sorted({hint["doc_id"] for hint in hints}),
                  dangling_parent_ref_count=len(missing), dangling_parent_count=len(set(missing)),
                  shared_ancestors=sorted(shared),
                  shared_ancestor_note="共享祖先的定义将保留在种子中，删除原文档后仍保留。" if shared else "")
    return seed, tree, (global_present, global_sha), report


def diagnose_legacy_ontology(base):
    """Local metadata only. External transaction state and full artifacts remain unverified."""
    _check_legacy_redirects(base, full=False)
    _check_legacy_metadata_identities(base)
    require(not any(present(base / name) for name in (PUB, RECEIPTS, INTENT, STAGING_INTENT, CLEANUP_INTENT))
            and not list((base / ".runtime").glob("bootstrap-seed-*")), "bootstrap_blocked")
    structure = _collect_legacy_ontology_structure(base)
    _, _, _, report = _build_minimal_legacy_seed(base, structure)
    return dict(report, local_markers_v1=True, unverified_checks=[
        "runtime_configuration", "external_transaction_dir", "upload_intake", "originals",
        "raw_text", "summaries", "relations", "library_lock_acquisition", "running_process_orphans",
    ])


def extract_legacy_seed(base, *, cfg=None):
    """Prove the candidate against the full bootstrap inventory before returning bytes."""
    _check_legacy_redirects(base, full=True)
    _check_legacy_metadata_identities(base)
    cfg = cfg or load_compile_runtime_config(base)
    validate_v2_transaction_dir(base, cfg.transaction_dir)
    require(evaluate_library_mode(base, cfg) == "v1" and not entries(cfg.transaction_dir)
            and not entries(cfg.upload_intake_dir) and not any(v1.find_orphan_compiling_docs(base)),
            "bootstrap_blocked")
    structure = _collect_legacy_ontology_structure(base)
    seed, precheck_tree, global_fp, report = _build_minimal_legacy_seed(base, structure)
    seed_bytes = encode(seed)
    inv = inventory(base, seed_bytes)
    _check_legacy_metadata_identities(base)
    global_path = base / "meta/ontology/global_ontology.yaml"
    require(present(global_path) == global_fp[0], "ontology_mismatch")
    if global_fp[0]:
        _, digest = _load_legacy_global_ontology(global_path)
        require(digest == global_fp[1], "ontology_mismatch")
    expected = dict(structure["extracts"])
    compiled = {doc for doc, item in inv.documents.items() if item["status"] == "compiled"}
    require(compiled == inv.derived.keys() == expected.keys(), "ontology_mismatch")
    _validate_index_searchable_fields(inv.index)
    extracts = []
    for doc, artifacts in inv.derived.items():
        _validate_summary_searchable_fields(parse_yaml(artifacts["summary.yaml"]))
        extracts.append((doc, parse_yaml(artifacts["ontology.yaml"])["ontology_nodes"]))
    for entity, name in enumerate(("knowledge_graph.yaml", "entity_relations.yaml")):
        normalize_edges(parse_yaml(inv.generation[name])["edges"], inv.documents, entity, legacy=True)
    require(dict(extracts) == expected, "ontology_mismatch")
    tree = parse_yaml(inv.generation["global_ontology.yaml"])
    require(tree == precheck_tree, "ontology_mismatch")
    superseded_full = _prove_legacy_rebuild(seed, extracts, tree)
    require(superseded_full == report["superseded_grandparent_hints"], "ontology_mismatch")
    return seed_bytes, report
