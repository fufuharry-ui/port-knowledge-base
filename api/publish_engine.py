"""Write side of the published generation protocol."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
import os
import subprocess
import sys

import psutil
from fastapi import HTTPException

from api import publish_store as store, publish_transactions as tx, durable_fs as fs
from api import compile_transactions as v1, process_tree as processes, upload_intake
from api.compile_jobs import COMPILE_EXECUTION_LOCK
from api.publish_binding import (
    PublishError, canonical, entries, held_library_lock_scope, present, read, require, token,
    _no_v2_markers, validate_v2_transaction_dir,
)
from api.publish_reader import PublishedSnapshotReader
from api.runtime_guard import load_compile_runtime_config, redirected
from scripts.ingest import prepare_ingest, IngestParseError, get_file_hash


_ONTOLOGY_ERRORS = frozenset({
    "invalid_ontology", "conflicting_term", "dangling_parent", "ontology_cycle",
    "grandparent_conflict", "ontology_duplicate", "ontology_unreachable",
})


class ProcessUnconfirmed(PublishError):
    pass


def _identity(pid, base, doc):
    proc = psutil.Process(pid)
    born, exe, cwd = proc.create_time(), proc.exe(), proc.cwd()
    fingerprint = processes.command_fingerprint(proc.cmdline())
    require(born > 0 and exe and cwd and canonical(exe) == canonical(sys.executable)
            and canonical(cwd) == canonical(base) and fingerprint == "scripts.compile|" + doc
            and proc.is_running(), "identity_mismatch")
    group = pid if os.name == "nt" else os.getpgid(pid)
    return processes.ProcessIdentity(pid, born, exe, cwd, fingerprint, group, processes.PLATFORM)


def _abort_handle(popen, base, doc):
    try:
        if popen.stdin and not popen.stdin.closed:
            popen.stdin.close()
    except OSError:
        pass
    try:
        popen.kill()
        popen.wait(timeout=10)
        require(popen.poll() is not None, "exit_unconfirmed")
        tx._scan_strict_v2_survivors(base, doc)
    except Exception:
        raise ProcessUnconfirmed("exit_unconfirmed") from None


def spawn_v2_compile_process(base, cfg, m):
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(
        ("COMPILE_", "PKB_", "PYTHON")) or k in {"COMPILE_MODEL", "COMPILE_ENABLE_THINKING"}}
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", COMPILE_TRANSACTION_DIR=str(cfg.transaction_dir),
               PKB_V2_JOB=m.job_id, PKB_V2_SANDBOX=str(cfg.transaction_dir / m.sandbox_relpath))
    flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if (
        os.name == "nt") else {"start_new_session": True}
    popen = subprocess.Popen([sys.executable, "-X", "pkb_compile_start_pipe", "-X", "pkb_v2",
        "-m", "scripts.compile", m.doc_id], cwd=base, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    try:
        identity = _identity(popen.pid, base, m.doc_id)
        return processes.SpawnedProcess(popen, identity, identity.command_fingerprint)
    except Exception:
        _abort_handle(popen, base, m.doc_id)
        raise


@contextmanager
def controlled_worker(base, args, module, relate):
    require("pkb_compile_start_pipe" in sys._xoptions and len(args) == 1 and token(args[0])
            and canonical(base) == canonical(Path.cwd()), "invalid_worker")
    cfg = load_compile_runtime_config(base)
    t = cfg.transaction_dir
    validate_v2_transaction_dir(base, t)
    record = asdict(_identity(os.getpid(), base, args[0]))
    if "pkb_v2" not in sys._xoptions:
        _no_v2_markers(base, cfg)
        jobs = [v1.load_manifest(path) for path in entries(t) if not path.name.startswith(".")]
        require(sum(m.doc_id == args[0] and m.state == v1.TransactionState.RUNNING
                    and m.process is not None and asdict(m.process) == record for m in jobs) == 1,
                "unbound_worker")
        with held_library_lock_scope(base, t):
            yield
        return
    job = os.environ["PKB_V2_JOB"]
    require(token(job))
    m = tx.load_v2_manifest(store.safe_path(t, job))
    require(tx.manifest_is_extended(m) and m.process == record and m.state == "RUNNING"
            and m.doc_id == args[0], "unbound_worker")
    tx._check_active(base, t, m.library_id)
    tx._prove_active(base, m)
    sandbox = store.safe_path(t, m.sandbox_relpath)
    require(sandbox == Path(os.environ["PKB_V2_SANDBOX"]) and sandbox.is_dir()
            and not redirected(t), "wrong_sandbox")
    for p in sandbox.rglob("*"):
        require(not redirected(p) and (p.is_dir() or p.stat().st_nlink == 1), "unsafe_sandbox")
    for namespace in (module, vars(relate)):
        for key, value in list(namespace.items()):
            if isinstance(value, Path) and key.endswith(("_DIR", "_FILE")):
                namespace[key] = sandbox / value.relative_to(base)
    os.environ.pop("COMPILE_TRANSACTION_DIR", None)
    with held_library_lock_scope(sandbox, load_compile_runtime_config(sandbox).transaction_dir, "sandbox"):
        yield


def materialize(folder, snapshot, m, upload):
    sandbox = store.safe_path(folder, "sandbox")
    fs.durable_makedirs(sandbox, exist_ok=False)
    doc = m.doc_id
    if upload:
        files = upload
    else:
        files = {"raw.txt": snapshot.texts[doc].encode(), "meta.yaml": store.encode(snapshot.metadata[doc])}
    meta = store.parse_yaml(files["meta.yaml"])
    meta.pop("error_code", None)
    meta.pop("error_message", None)
    sandbox_ontology = snapshot.ontology
    if m.kind in {"recompile", "new_version"}:
        root = snapshot.base / store.PUB
        other_docs = {k: v for k, v in snapshot.documents.items() if k != doc}
        sandbox_ontology = store.rebuild_active_ontology(
            root, snapshot.row["seed_sha256"], other_docs, snapshot.ontology)
        old = snapshot.documents.get(doc)
        if old and old["status"] == "compiled" and old.get("compile_id"):
            path = f"derived/{doc}/{old['doc_version_id']}/{old['compile_id']}/ontology.yaml"
            previous = read(store.safe_path(root, path))
            require(previous.get("doc_id") == doc, "invalid_ontology")
            nodes = {}
            for _, term, parent, definition in store._walk_ontology(
                    previous.get("ontology_nodes"), allow_legacy_compat=True):
                store._merge_ontology_term(nodes, term, parent, definition)
            for value in nodes.values():
                del value["term"]
            fs.durable_write_bytes(store.safe_path(sandbox, "meta/ontology/_prev_self.yaml"),
                                   store.encode({"nodes": nodes}), no_overwrite=True)
    for name, payload in {
        f"raw/{doc}.txt": files["raw.txt"], f"raw/{doc}.meta.yaml": store.encode(meta),
        "wiki/index.yaml": store.encode(snapshot.index),
        "meta/ontology/global_ontology.yaml": store.encode(sandbox_ontology),
        "meta/relations/knowledge_graph.yaml": store.encode({"edges": []}),
        "meta/ontology/entity_relations.yaml": store.encode({"edges": []}),
    }.items():
        fs.durable_write_bytes(store.safe_path(sandbox, name), payload, no_overwrite=True)


def _ontology_failure_marker(folder, doc):
    try:
        path = store.safe_path(folder, f"sandbox/raw/{doc}.meta.yaml")
        if not path.is_file() or path.stat().st_nlink != 1:
            return False
        meta = read(path)
        return meta.get("status") == "error" and meta.get("error_code") == "invalid_ontology"
    except (OSError, PublishError, ValueError):
        return False


def _compile(base, cfg, folder, m):
    worker = spawn_v2_compile_process(base, cfg, m)
    popen = worker.popen
    try:
        with tx.PUBLISH_STATE_LOCK:
            m = tx.transition(folder, m, "RUNNING", process=asdict(worker.identity))
        popen.stdin.write(b"1")
        popen.stdin.close()
        exit_code = popen.wait(timeout=cfg.timeout_seconds)
        tx._scan_strict_v2_survivors(base, m.doc_id)
        if exit_code:
            if _ontology_failure_marker(folder, m.doc_id):
                raise PublishError("invalid_ontology")
            raise PublishError("compile_failed")
    except Exception:
        if popen.poll() is None:
            _abort_handle(popen, base, m.doc_id)
        raise
    return m


def build_generation(snapshot, folder, m, upload=None):
    root = snapshot.base / store.PUB
    doc = m.doc_id
    docs = snapshot.documents.copy()
    objects = snapshot.generation["objects"].copy()
    index = [d for d in snapshot.index["documents"] if d["id"] != doc]
    kg = [e for e in snapshot.kg["edges"] if doc not in (e["source"], e["target"])]
    entities = [e for e in snapshot.entity["edges"] if e["doc_id"] != doc]
    if m.kind == "new_version":
        del objects[f"versions/{doc}/{docs[doc]['doc_version_id']}"]
    if doc in docs and docs[doc].get("compile_id"):
        old = docs[doc]
        del objects[f"derived/{doc}/{old['doc_version_id']}/{old['compile_id']}"]
    if m.kind == "delete":
        docs[doc] = dict({k:v for k,v in docs[doc].items() if k != "compile_id"}, status="deleted")
    else:
        docs[doc] = dict(status="compiled", original_present=True if m.kind in {"upload", "new_version"}
                         else docs[doc]["original_present"],
                         doc_version_id=m.reserved_doc_version_id, compile_id=m.reserved_compile_id)
        sandbox = store.safe_path(folder, "sandbox")

        def artifact(name):
            return read(store.safe_path(sandbox, name))

        require(artifact(f"raw/{doc}.meta.yaml")["status"] == "compiled")
        item = store._by_id(artifact("wiki/index.yaml")["documents"])[doc]
        if m.kind in {"upload", "new_version"}:
            expected = "sha256:" + store.sha(upload["original"])
            meta = store.parse_yaml(upload["meta.yaml"])
            require(item.get("file_hash") == meta.get("file_hash") == expected, "index_hash_mismatch")
        index.append(dict(item, **docs[doc]))
        derived = {}
        for path, kind in (("wiki", "summary"), ("meta/ontology", "ontology"),
                           ("meta/relations", "relations")):
            output = artifact(f"{path}/{doc}.{kind}.yaml")
            if kind == "summary":
                store._validate_summary_searchable_fields(output)
            require(output["doc_id"] == doc)
            if kind == "relations":
                require(isinstance(output["relations"], list))
            derived[kind + ".yaml"] = store.encode(output)
        for claim in m.owned_claims[:-1]:
            payload = upload if claim["target"].startswith("versions/") else derived
            store.publish_object(root, claim, m.job_id, m.library_id, payload)
            objects[claim["target"]] = {p.name: fs.sha256_file(p) for p in entries(root / claim["target"])}
        new_kg = artifact("meta/relations/knowledge_graph.yaml")["edges"]
        new_ent = artifact("meta/ontology/entity_relations.yaml")["edges"]
        require(all(e["source"] == doc for e in new_kg) and all(e["doc_id"] == doc for e in new_ent))
        kg.extend(store.normalize_edges(new_kg, docs, False, fresh=True))
        entities.extend(store.normalize_edges(new_ent, docs, True, fresh=True))
    seed = snapshot.row["seed_sha256"]
    tree = store.rebuild_active_ontology(root, seed, docs, snapshot.ontology, strict_docs={doc})
    store._validate_index_searchable_fields({"documents": index})
    files = {"index.yaml": store.encode({"documents": index}), "global_ontology.yaml": store.encode(tree),
             "knowledge_graph.yaml": store.encode({"edges": kg}),
             "entity_relations.yaml": store.encode({"edges": entities})}
    gen = store.encode(dict(schema_version=2, library_id=m.library_id, job_id=m.job_id,
        generation_id=m.reserved_generation_id, seed_sha256=seed, documents=docs, objects=objects,
        files={k:store.sha(v) for k,v in files.items()}, base_generation_id=m.base_generation_id,
        base_generation_sha256=m.base_generation_sha256))
    store.publish_object(root, m.owned_claims[-1], m.job_id, m.library_id, {**files, "generation.yaml": gen})
    return dict(generation_id=m.reserved_generation_id, generation_sha256=store.sha(gen),
                seed_sha256=seed, allocation_committed=True, reservation_committed=True)


def _commit(base, cfg, folder, m, changes):
    with tx.PUBLISH_STATE_LOCK:
        proposed = tx._validate(tx.replace(m, state="COMMITTED", **changes))
        tx._prove_active(base, proposed)
        try:
            m = tx.transition(folder, m, "COMMITTED", **changes)
        except Exception:
            m = tx.load_v2_manifest(folder)
            if m != proposed:
                raise
        tx._forward_commit(base, m)
        tx._settle(base, cfg.transaction_dir, folder, m)


def _fail(runtime, base, folder, error):
    try:
        with tx.PUBLISH_STATE_LOCK:
            if (isinstance(error, ProcessUnconfirmed) or not folder or not present(folder)
                    or present(base / tx.CLEANUP_INTENT) or present(base / tx.STAGING_INTENT)):
                raise PublishError("recovery_required")
            cfg = runtime.config
            m = tx.load_v2_manifest(folder)
            if m.state == "COMMITTED":
                tx._forward_commit(base, m)
            elif m.state != "ROLLED_BACK":
                code = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "compile_failed"
                if m.kind in tx.PROCESS_KINDS and isinstance(error, PublishError) and str(error) in _ONTOLOGY_ERRORS:
                    code = "invalid_ontology"
                m = tx._rollback(base, cfg, folder, m, code)
            tx._settle(base, cfg.transaction_dir, folder, m)
    except Exception:
        runtime.readiness.mark_recovery_required("recovery_required")


def run_job(runtime, snapshot, folder, m, upload):
    with COMPILE_EXECUTION_LOCK:
        try:
            m = _compile(snapshot.base, runtime.config, folder, m)
            changes = build_generation(snapshot, folder, m, upload)
            _commit(snapshot.base, runtime.config, folder, m, changes)
        except Exception as exc:
            _fail(runtime, snapshot.base, folder, exc)


def _upload(base, cfg, snapshot, file, name):
    return _prepare_file(base, cfg, file, name, snapshot=snapshot)


def _prepare_new_version(base, cfg, doc, file, name):
    return _prepare_file(base, cfg, file, name, doc=doc)[1]


def _prepare_file(base, cfg, file, name, *, snapshot=None, doc=None):
    before = set(entries(cfg.upload_intake_dir))
    require(not before, "pending_intake")
    try:
        try:
            staged = upload_intake.stage_upload(file, cfg, safe_name=name)
        except Exception:
            raise HTTPException(503, detail={"code": "compile_transaction_unavailable"}) from None
        path = staged.staged_file
        if snapshot is not None:
            digest = get_file_hash(path)
            matches = [d["id"] for d in snapshot.catalog() if d.get("file_hash") == digest]
            if matches:
                return min(matches), None
            options = {"existing_doc_ids": set(read(base / store.PUB / "id_registry.yaml")["ids"])}
        else:
            options = {"doc_id": doc}
        try:
            prepared = prepare_ingest(path, base_dir=base, **options)
            if not prepared.text_bytes.decode("utf8").strip():
                raise ValueError
        except (IngestParseError, ValueError):
            raise HTTPException(422, detail="document_processing") from None
        meta = dict(prepared.meta, approval_status="unreviewed")
        return prepared.doc_id, {"meta.yaml": store.encode(meta),
                                 "raw.txt": prepared.text_bytes, "original": path.read_bytes()}
    finally:
        tx.cleanup_intake(cfg, set(entries(cfg.upload_intake_dir)) - before)


def submit(runtime, base, schedule_lock, kind, *, tasks=None, doc=None, file=None, name=None):
    busy = HTTPException(409, detail={"code": "knowledge_base_busy"})
    if not schedule_lock.acquire(blocking=False):
        raise busy
    try:
        if not COMPILE_EXECUTION_LOCK.acquire(blocking=False):
            raise busy
        folder = None
        try:
            runtime.readiness.require_ready()
            cfg = runtime.config
            snapshot = PublishedSnapshotReader(base, cfg).load()
            if snapshot.busy:
                raise busy
            upload = None
            current = snapshot.row["generation_id"]
            if kind == "upload":
                doc, upload = _upload(base, cfg, snapshot, file, name)
                if not upload:
                    return dict(status="skipped", skipped=True, doc_id=doc, filename=file.filename,
                                message="文件已存在，已跳过", job_id=None, generation_id=current)
            elif doc not in snapshot.metadata:
                raise HTTPException(404, detail="document_missing")
            elif kind == "new_version":
                upload = _prepare_new_version(base, cfg, doc, file, name)
            elif kind == "recompile" and doc not in snapshot.texts:
                raise HTTPException(422, detail="missing_raw_text")
            with tx.PUBLISH_STATE_LOCK:
                m = tx.prepare_manifest(base, kind, doc)
                folder = tx.stage_transaction(base, cfg, m)
                tx.persist_acceptance(base, m)
                m = tx.allocate(base, folder, m)
            response = dict(job_id=m.job_id, doc_id=doc, base_generation_id=current)
            if kind == "delete":
                changes = build_generation(snapshot, folder, m)
                _commit(base, cfg, folder, m, changes)
                return dict(response, status="deleted", removed=True, generation_id=m.reserved_generation_id)
            materialize(folder, snapshot, m, upload)
            tasks.add_task(run_job, runtime, snapshot, folder, m, upload)
            if kind == "recompile":
                return dict(response, status="recompiling")
            if kind == "new_version":
                return dict(response, status="processing", filename=name,
                            target_doc_version_id=m.reserved_doc_version_id,
                            target_compile_id=m.reserved_compile_id)
            return dict(response, status="processing", filename=file.filename, skipped=False)
        except HTTPException:
            raise
        except Exception as exc:
            _fail(runtime, base, folder, exc)
            if runtime.readiness.snapshot()[0] != "ready":
                raise HTTPException(503, detail={"code": "recovery_required"}) from None
            if isinstance(exc, PublishError) and str(exc) in _ONTOLOGY_ERRORS:
                raise HTTPException(422, detail={"code": "invalid_ontology"}) from None
            raise HTTPException(503, detail={"code": "compile_transaction_unavailable"}) from None
        finally:
            COMPILE_EXECUTION_LOCK.release()
    finally:
        schedule_lock.release()


def job_status(base, cfg, job_id):
    if not token(job_id):
        raise HTTPException(404)
    with tx.PUBLISH_STATE_LOCK:
        _, active, _ = tx.verify_online_active(base, cfg)
        path = base / store.RECEIPTS / "terminal" / (job_id + ".yaml")
        if active and active.job_id == job_id:
            row = tx._row(active)
            if row["state"] == "COMMITTED" and row not in store.history_rows(base / store.PUB):
                row.update(state="RUNNING", generation_id=None)
        elif present(path):
            row = read(path)
            if row["job_id"] != job_id:
                raise HTTPException(404)
        else:
            raise HTTPException(404)
        result = {k:row.get(k) for k in ("job_id", "kind", "doc_id", "state", "base_generation_id",
                                         "generation_id", "error_code")}
        if (set(row) == store.ROW_KEYS_V2_EXT and row["kind"] in tx.PROCESS_KINDS
                and row["reserved_doc_version_id"] is not None):
            result.update(target_doc_version_id=row["reserved_doc_version_id"],
                          target_compile_id=row["reserved_compile_id"])
        if row["state"] == "ROLLED_BACK" and set(row) == store.ROW_KEYS_V2_LEGACY:
            result["error_code"] = "legacy_rollback"
        return result
