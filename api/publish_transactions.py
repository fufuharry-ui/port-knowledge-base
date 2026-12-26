"""Publication journal and restart engine. Online and restart paths share the same disk proofs."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
import json
import re
import secrets
import shutil

import os
import threading
import time

import psutil

from api import compile_transactions as v1, durable_fs as fs, process_tree as processes
from api import publish_store as store
from api.publish_binding import (
    INTENT, LOCAL, EXTERNAL, PublishError, bootstrap_intent, canonical, digest_ok,
    entries, evaluate_library_mode, external_binding, local_binding, parse_yaml, present, read, require,
    token, STAGING_INTENT, CLEANUP_INTENT, classify_v2_evidence, validate_v2_transaction_dir,
)
from api.runtime_guard import library_locks, load_compile_runtime_config, realpath_norm, redirected

ARTIFACT_TYPES = frozenset({"doc_version", "derived", "generation", "doc_evidence_chunks"})
PROCESS_KINDS = {"upload", "recompile", "new_version"}
TERMINAL = {"COMMITTED", "ROLLED_BACK"}
V2_ALLOWED_TRANSITIONS_BY_KIND = {
    kind: {
        "PREPARED": {"SCHEDULED" if kind in PROCESS_KINDS else "COMMITTED", "ROLLBACKING"},
        "SCHEDULED": {"RUNNING", "ROLLBACKING"} if kind in PROCESS_KINDS else set(),
        "RUNNING": {"COMMITTED", "ROLLBACKING"} if kind in PROCESS_KINDS else set(),
        "ROLLBACKING": {"ROLLED_BACK"}, "COMMITTED": set(), "ROLLED_BACK": set(),
    } for kind in store.KINDS
}


@dataclass(frozen=True)
class ManifestV2:
    job_id: str
    library_id: str
    kind: str
    state: str
    owned_claims: list[dict]
    allocated_ids: list[str]
    prev_sha256: str
    ledger_watermark: dict
    schema_version: int = 2
    doc_id: str | None = None
    process: dict | None = None
    allocation_committed: bool = False
    rollback_mode: str | None = None
    operation_id: str | None = None
    seed_sha256: str | None = None
    seed_mode: str | None = None
    reused_existing_seed: bool = False
    initial_allocations_sha256: str | None = None
    initial_allocations_bytes_len: int | None = None
    initial_allocations_line_count: int | None = None
    initial_registry_sha256: str | None = None
    generation_id: str | None = None
    generation_sha256: str | None = None
    publish_applied: bool = False
    receipt_persisted: bool = False
    cleanup_verified: bool = False


    base_generation_id: str | None = None
    base_generation_sha256: str | None = None
    reserved_generation_id: str | None = None
    reserved_doc_version_id: str | None = None
    reserved_compile_id: str | None = None
    reservation_prev_sha256: str | None = None
    reservation_watermark: dict | None = None
    reservation_committed: bool | None = None
    error_code: str | None = None
    sandbox_relpath: str | None = None


EXTENDED = {f.name for f in fields(ManifestV2)[26:]}
LEGACY = {f.name for f in fields(ManifestV2)[:26]}
PUBLISH_STATE_LOCK = threading.RLock()
_CLEANING = {}


def manifest_is_extended(m):
    return any(getattr(m, name) is not None for name in EXTENDED)


def serialize_v2_manifest(m):
    data = asdict(m)
    return data if manifest_is_extended(m) else {k:v for k,v in data.items() if k in LEGACY}


def _claims(job, kind, doc, gen, version, compile_id):
    paths = []
    if kind in {"upload", "new_version"}:
        paths.append(f"versions/{doc}/{version}")
    if kind != "delete":
        paths.append(f"derived/{doc}/{version}/{compile_id}")
    paths.append(f"generations/{gen}")
    return [store.claim(job, str(i), path) for i, path in enumerate(paths)]


def _validate_extended(m):
    store.verify_job_identity(m.job_id, m.kind)
    require(m.kind in store.ACCEPTED_KINDS and
            store.number(m.base_generation_id, "G") and digest_ok(m.base_generation_sha256)
            and digest_ok(m.reservation_prev_sha256) and type(m.reservation_committed) is bool
            and m.sandbox_relpath == m.job_id + "/sandbox"
            and not m.reused_existing_seed and all(v is None for v in (
                m.seed_mode, m.operation_id, m.initial_registry_sha256, m.initial_allocations_sha256,
                m.initial_allocations_bytes_len, m.initial_allocations_line_count)), "invalid_extension")
    wm = m.reservation_watermark
    require(isinstance(wm, dict) and set(wm) == set(m.ledger_watermark)
            and digest_ok(wm["prefix_sha256"]) and all(type(wm[k]) is int and wm[k] >= 0
            for k in ("bytes_len", "line_count")), "invalid_watermark")
    a, r = m.allocation_committed, m.reservation_committed
    rollback = m.state in {"ROLLBACKING", "ROLLED_BACK"}
    if rollback:
        require(store.public_error_allowed(m.kind, m.error_code) and (not r or a) and
                (a == r or m.kind == "upload"), "invalid_rollback")
    else:
        require(a == r == (m.state != "PREPARED") and m.error_code is None, "invalid_flags")
    if m.state != "COMMITTED":
        require(m.generation_id is m.generation_sha256 is m.seed_sha256 is None
                and not m.publish_applied, "premature_commit")
    else:
        require(m.generation_id == m.reserved_generation_id, "wrong_generation")
    done = m.state == "ROLLED_BACK"
    require(m.allocated_ids == ([m.doc_id] if m.kind == "upload" and (not done or a) else []))
    if done and not r:
        require(m.reserved_generation_id is m.reserved_compile_id is m.reserved_doc_version_id is None
                and not m.owned_claims)
        return
    require(store.number(m.reserved_generation_id, "G") > store.number(m.base_generation_id, "G"))
    if m.kind == "delete":
        require(m.reserved_doc_version_id is m.reserved_compile_id is None)
    else:
        store.number(m.reserved_compile_id, "C")
        store.number(m.reserved_doc_version_id, "V")
    require(m.owned_claims == _claims(m.job_id, m.kind, m.doc_id, m.reserved_generation_id,
                                     m.reserved_doc_version_id, m.reserved_compile_id), "wrong_claims")


def _validate(m):
    store.verify_job_identity(m.job_id, m.kind, legacy=not manifest_is_extended(m))
    require(type(m.schema_version) is int and m.schema_version == 2 and token(m.job_id)
            and token(m.library_id) and m.kind in store.KINDS
            and m.state in V2_ALLOWED_TRANSITIONS_BY_KIND[m.kind], "invalid_manifest")
    require(all(type(flag) is bool for flag in (
        m.allocation_committed, m.reused_existing_seed, m.publish_applied,
        m.receipt_persisted, m.cleanup_verified)), "invalid_flags")
    require(not any((m.publish_applied, m.receipt_persisted, m.cleanup_verified))
            or m.state in TERMINAL, "premature_flags")
    require(not m.cleanup_verified or m.receipt_persisted, "premature_cleanup")
    store.check_claims(m.owned_claims, m.job_id)
    payload = store.ledger_bytes(m.allocated_ids)
    wm = m.ledger_watermark
    require(digest_ok(m.prev_sha256) and isinstance(wm, dict)
            and set(wm) == {"bytes_len", "line_count", "prefix_sha256"}
            and digest_ok(wm["prefix_sha256"])
            and all(type(wm[k]) is int and wm[k] >= 0 for k in ("bytes_len", "line_count")),
            "invalid_allocation")
    if m.kind == "bootstrap":
        require(m.state in ("PREPARED", "COMMITTED") and m.doc_id is None and
                token(m.operation_id) and m.seed_mode in ("empty", "explicit")
                and digest_ok(m.seed_sha256) and m.generation_id == "G1"
                and m.prev_sha256 == store.sha(b"") and wm == store.watermark(payload)
                and m.initial_allocations_sha256 == store.sha(payload)
                and type(m.initial_allocations_bytes_len) is int
                and m.initial_allocations_bytes_len == len(payload)
                and type(m.initial_allocations_line_count) is int
                and m.initial_allocations_line_count == len(m.allocated_ids)
                and m.initial_registry_sha256 == store.sha(store.encode({"ids": m.allocated_ids}))
                and m.allocation_committed == (m.state == "COMMITTED"), "invalid_bootstrap")
    else:
        require(token(m.doc_id), "invalid_doc_id")
    if m.state == "COMMITTED":
        require(m.allocation_committed and token(m.generation_id)
                and digest_ok(m.generation_sha256) and digest_ok(m.seed_sha256), "invalid_commit")
    if m.state in ("ROLLBACKING", "ROLLED_BACK"):
        require(m.rollback_mode in ("allocated", "unallocated_prepared") and
                (m.rollback_mode == "allocated") == m.allocation_committed, "invalid_rollback")
    else:
        require(m.rollback_mode is None, "invalid_rollback")
    if m.kind not in PROCESS_KINDS:
        synchronous = m.kind == "delete" and manifest_is_extended(m) and m.state == "RUNNING"
        require(m.process is None and (synchronous or m.state not in ("SCHEDULED", "RUNNING")),
                "invalid_process")
    elif m.state in ("RUNNING", "COMMITTED"):
        require(m.process is not None, "missing_process")
    if m.process is not None:
        require(m.state not in ("SCHEDULED", "PREPARED"), "unexpected_process")
        record = v1._parse_process(m.process)
        require(record and record.command_fingerprint == f"scripts.compile|{m.doc_id}"
                and Path(record.cwd).is_absolute() and record.executable, "invalid_process")
    if manifest_is_extended(m):
        _validate_extended(m)
    else:
        require(m.kind == "bootstrap" or m.state != "COMMITTED", "legacy_commit")
    return m


def load_v2_manifest(folder):
    try:
        data = read(folder / "manifest.yaml")
        require(set(data) in (LEGACY, LEGACY | EXTENDED), "invalid_manifest_fields")
        m = _validate(ManifestV2(**data))
        require(set(data) == LEGACY or manifest_is_extended(m) or m.state != "COMMITTED",
                "ambiguous_commit")
        quarantine = re.fullmatch(
            rf"\.cleanup-v2-{re.escape(m.library_id[:12])}-{re.escape(m.job_id)}-[a-f0-9]+",
            folder.name)
        require(folder.name == m.job_id or
                (folder.name == ".staging-v2-" + m.job_id and (m.kind == "bootstrap" or manifest_is_extended(m))
                 and m.state == "PREPARED") or
                (quarantine and m.state in TERMINAL and m.cleanup_verified), "manifest_location")
        return m
    except (KeyError, TypeError, OSError, ValueError, v1.TransactionError):
        raise PublishError("invalid_manifest") from None


def load_any_manifest(folder):
    version = read(folder / "manifest.yaml").get("schema_version")
    require(type(version) is int and version in (1, 2), "unknown_manifest_schema")
    return v1.load_manifest(folder) if version == 1 else load_v2_manifest(folder)


def transition(folder, m, state, **changes):
    allowed = V2_ALLOWED_TRANSITIONS_BY_KIND[m.kind][m.state]
    if m.kind == "delete" and manifest_is_extended(m):
        if m.state == "PREPARED":
            allowed = {"RUNNING", "ROLLBACKING"}
        elif m.state == "RUNNING":
            allowed = {"COMMITTED", "ROLLBACKING"}
    require(state in allowed and load_v2_manifest(folder) == m, "illegal_transition")
    updated = _validate(replace(m, state=state, **changes))
    fs.durable_write_yaml(folder / "manifest.yaml", serialize_v2_manifest(updated))
    return updated


def scan_orphans(base, doc_id=None):
    """No recorded identity means no signals. Ignore only vanished or non-compiler tasks."""
    try:
        for proc in psutil.process_iter():
            try:
                try:
                    cmdline = proc.cmdline() or []
                    fp = processes.command_fingerprint(cmdline)
                except psutil.AccessDenied:
                    # Protected system tasks may deny command lines even to administrators.
                    if os.name == "nt" and proc.name().lower() in ("", "registry", "memcompression", "lsaiso.exe",
                                               "system", "system idle process"):
                        continue
                    raise
                script = fp.partition("|")[0].replace("\\", "/")
                probe = processes.ProcessIdentity(0, 0, "", str(base),
                    "scripts.compile|" + (doc_id or fp.rpartition("|")[2]), 0, "")
                compiler = (script in ("scripts.compile", "scripts.relate",
                                       "scripts/compile.py", "scripts/relate.py")
                            or script.endswith(("/scripts/compile.py", "/scripts/relate.py")))
                if (processes._is_recorded_tree_fingerprint(probe, fp) or
                        (compiler and (not doc_id or doc_id in cmdline[1:]))):
                    require(realpath_norm(proc.cwd()) != realpath_norm(base), "orphan_compiler")
            except psutil.NoSuchProcess:
                continue
    except (psutil.Error, OSError, ValueError):
        raise PublishError("process_scan_failed") from None


def _stop_recorded(base, cfg, m):
    if m.process:
        require(canonical(m.process["cwd"]) == canonical(base), "foreign_process")
        identity = processes.ProcessIdentity(**m.process)
        status = processes.verify_process_identity(identity)
        require(status.status in ("verified", "process_gone"), "identity_mismatch")
        result = processes.terminate_process_tree(identity, cfg.termination_grace_seconds)
        require(result.success and not result.survivors, "process_tree_unconfirmed")
    elif m.kind in PROCESS_KINDS and m.state in ("SCHEDULED", "ROLLBACKING"):
        scan_orphans(base, m.doc_id)


def _phase(base, intent, phase):
    intent = dict(intent, phase=phase)
    fs.durable_write_yaml(base / INTENT, intent)
    return intent


def _seed_path(root, digest):
    return store.safe_path(root, f"seeds/{digest}.yaml")


def publish_seed(root, payload):
    digest = store.sha(payload)
    path = _seed_path(root, digest)
    if present(path):
        require(fs.sha256_file(path) == digest, "seed_digest")
        return True
    fs.durable_write_bytes(path, payload, no_overwrite=True)
    return False


def bootstrap(base, *, seed_ontology=None, seed_mode=None):
    require((seed_mode == "empty" and seed_ontology is None) or
            (seed_ontology is not None and seed_mode is None), "seed_mode_required")
    base = Path(base)
    cfg = load_compile_runtime_config(base)
    t, root = cfg.transaction_dir, base / store.PUB
    validate_v2_transaction_dir(base, t)
    with library_locks(base, t):
        require(evaluate_library_mode(base, cfg) == "v1" and not entries(t)
                and not entries(cfg.upload_intake_dir) and not any(v1.find_orphan_compiling_docs(base)), "bootstrap_blocked")
        seed = Path(seed_ontology).read_bytes() if seed_ontology is not None else store.EMPTY_SEED
        inv = store.inventory(base, seed)
        scan_orphans(base)
        fs.probe_durable_directory(t)
        library, op, job = (secrets.token_hex(10) for _ in range(3))
        digest = store.sha(seed)
        snapshot = None
        if seed_ontology is not None:
            snapshot = f".runtime/bootstrap-seed-{op}.yaml"
            fs.durable_write_bytes(base / snapshot, seed, no_overwrite=True)
            require(fs.sha256_file(base / snapshot) == digest, "seed_digest")
        header = dict(schema_version=2, library_id=library)
        intent = dict(header, phase="intent_recorded", operation_id=op, bootstrap_job_id=job,
                      target_transaction_dir=canonical(t), seed_mode=seed_mode or "explicit",
                      seed_sha256=digest, seed_snapshot_relpath=snapshot)
        fs.durable_write_yaml(base / INTENT, intent, no_overwrite=True)
        fs.durable_write_yaml(t / EXTERNAL, dict(header, state="initializing",
                              operation_id=op, bound_base_dir=canonical(base)), no_overwrite=True)
        intent = _phase(base, intent, "external_bound")
        fs.durable_write_yaml(base / LOCAL, dict(header, state="initializing",
                              bound_transaction_dir=canonical(t)), no_overwrite=True)
        intent = _phase(base, intent, "local_bound")
        ids = list(inv.documents)
        ledger = store.ledger_bytes(ids)
        claims = store.bootstrap_claims(inv, job)
        m = _validate(ManifestV2(
            job_id=job, library_id=library, kind="bootstrap", state="PREPARED",
            allocated_ids=ids, owned_claims=claims, operation_id=op, generation_id="G1",
            prev_sha256=store.sha(b""), ledger_watermark=store.watermark(ledger),
            seed_mode=intent["seed_mode"], seed_sha256=digest,
            reused_existing_seed=present(_seed_path(root, digest)),
            initial_allocations_sha256=store.sha(ledger), initial_allocations_bytes_len=len(ledger),
            initial_allocations_line_count=len(ids),
            initial_registry_sha256=store.sha(store.encode({"ids": ids}))))
        staging, folder = t / (".staging-v2-" + job), t / job
        fs.durable_write_yaml(staging / "manifest.yaml", serialize_v2_manifest(m), no_overwrite=True)
        fs.durable_publish_directory(staging, folder)
        intent = _phase(base, intent, "prepared")
        generation = store.build_bootstrap(root, inv, claims, library, job, digest)
        require(publish_seed(root, seed) == m.reused_existing_seed, "seed_race")
        try:
            m = transition(folder, m, "COMMITTED", allocation_committed=True,
                           generation_sha256=generation)
        except Exception:
            # A failed parent sync/readback can follow an already visible commit.
            m = load_v2_manifest(folder)
            if m.state != "COMMITTED":
                raise
        _finish_bootstrap(base, t, intent, folder, m)
        return dict(status="v2_active", job_id=job, library_id=library,
                    documents=len(ids), active=len(inv.derived),
                    unreferenced_legacy_files=inv.unreferenced_legacy_files)


def _row(m):
    committed = m.state == "COMMITTED"
    row = dict(schema_version=2, library_id=m.library_id, job_id=m.job_id, kind=m.kind,
                state=m.state, generation_id=m.generation_id if committed else None,
                generation_sha256=m.generation_sha256 if committed else None,
                seed_sha256=m.seed_sha256 if committed else None,
                allocated_ids=m.allocated_ids, ledger_watermark=m.ledger_watermark)
    if manifest_is_extended(m):
        row.update({k: getattr(m, k) for k in store.ROW_KEYS_V2_EXT - store.ROW_KEYS_V2_LEGACY})
    return row


def _check_active(base, t, library):
    local, external = local_binding(base), external_binding(t)
    require(local["library_id"] == external["library_id"] == library
            and external["bound_base_dir"] == canonical(base)
            and local["bound_transaction_dir"] == canonical(t)
            and local["state"] == external["state"] == "active"
            and "rebind_intent" not in local, "binding_mismatch")


def persist_acceptance(base, m):
    """Non-terminal audit only. Never use acceptance to prove a ledger prefix."""
    _validate(m)
    require(m.kind != "bootstrap" and m.state not in TERMINAL
            and m.library_id == local_binding(base)["library_id"], "invalid_acceptance")
    directory = base / store.RECEIPTS / "accepted"
    require(not redirected(directory.parent) and not redirected(directory), "redirected_receipts")
    fs.durable_write_yaml(directory / (m.job_id + ".yaml"), dict(
        schema_version=2, library_id=m.library_id, job_id=m.job_id, kind=m.kind, state="ACCEPTED"
    ), no_overwrite=True)


def _receipt(base, m):
    return base / store.RECEIPTS / "terminal" / (m.job_id + ".yaml")


def verify_terminal(base, t, folder, m):
    _check_active(base, t, m.library_id)
    require(m.state in TERMINAL and load_v2_manifest(folder) == m
            and read(_receipt(base, m)) == _row(m), "terminal_proof")
    store.verify_static(base)
    if m.state == "ROLLED_BACK":
        for c in m.owned_claims:
            for field in ("building", "target"):
                require(not present(store.safe_path(base / store.PUB, c[field])), "rollback_incomplete")


def _quarantine(folder, m):
    if folder.name == m.job_id:
        name = f".cleanup-v2-{m.library_id[:12]}-{m.job_id}-{secrets.token_hex(4)}"
        target = folder.with_name(name)
        fs.durable_publish_directory(folder, target)
        folder = target
    shutil.rmtree(folder)
    fs.fsync_parent_directory(folder)


def _settle(base, t, folder, m):
    _check_active(base, t, m.library_id)
    dest = _receipt(base, m)
    row = _row(m)
    temps = _receipt_temps(base, m, row)
    store.verify_static(base, pending=row, allowed_tmp=temps)
    exists = present(dest)
    require(exists or not (m.receipt_persisted or m.cleanup_verified), "receipt_missing")
    for p in temps:
        fs.durable_unlink(p)
    if not exists:
        fs.durable_write_yaml(dest, row, no_overwrite=True)
    if not m.cleanup_verified:
        m = replace(m, publish_applied=m.state == "COMMITTED", receipt_persisted=True,
                    cleanup_verified=True)
        fs.durable_write_yaml(folder / "manifest.yaml", serialize_v2_manifest(m))
    verify_terminal(base, t, folder, m)
    if m.kind == "bootstrap":
        _quarantine(folder, m)
    else:
        name = (f".cleanup-v2-{m.library_id[:12]}-{m.job_id}-{secrets.token_hex(4)}"
                if folder.name == m.job_id else folder.name)
        intent = dict(_intent_header(base, m), phase="quarantine_cleanup", name=name, row=row)
        fs.durable_write_yaml(base / CLEANUP_INTENT, intent, no_overwrite=True)
        _finish_quarantine(base, t, intent)


def _drop_intent(base, intent):
    rel = intent["seed_snapshot_relpath"]
    if rel and present(base / rel):
        require(fs.sha256_file(base / rel) == intent["seed_sha256"], "seed_digest")
        fs.durable_unlink(base / rel)
    fs.durable_unlink(base / INTENT)


def _match_bootstrap(m, intent):
    require(m.kind == "bootstrap" and m.job_id == intent["bootstrap_job_id"] and
            all(getattr(m, k) == intent[k] for k in
                ("library_id", "operation_id", "seed_mode", "seed_sha256")), "bootstrap_identity")


def _finish_bootstrap(base, t, intent, folder, m):
    _match_bootstrap(m, intent)
    require(intent["phase"] != "aborting" and m.state == "COMMITTED", "bootstrap_not_committed")
    root, row = base / store.PUB, _row(m)
    local, external = local_binding(base), external_binding(t)
    require(local["library_id"] == external["library_id"] == m.library_id
            and local["bound_transaction_dir"] == canonical(t)
            and external["bound_base_dir"] == canonical(base), "binding_mismatch")
    store.verify_generation(root, row, m.allocated_ids)
    ledger = store.ledger_bytes(m.allocated_ids)
    outputs = [
        (root / "id_allocations.jsonl", ledger),
        (root / "id_registry.yaml", store.encode({"ids": m.allocated_ids})),
        (root / "current.yaml", store.encode(row)),
        (root / "applied_history.yaml", store.encode([row])),
    ]
    # Never repair a conflicting or out-of-order prefix by overwriting evidence.
    missing = False
    for path, payload in outputs:
        if present(path):
            require(not missing and path.read_bytes() == payload, "bootstrap_conflict")
        else:
            missing = True
    if missing:
        require(external["state"] == local["state"] == "initializing", "lost_commit_evidence")
    for path, payload in outputs:
        if not present(path):
            fs.durable_write_bytes(path, payload)
        require(path.read_bytes() == payload, "bootstrap_write")
    if external["state"] == "initializing":
        require(local["state"] == "initializing" and external["operation_id"] == m.operation_id)
        del external["operation_id"]
        fs.durable_write_yaml(t / EXTERNAL, dict(external, state="active"))
    if local["state"] == "initializing":
        fs.durable_write_yaml(base / LOCAL, dict(local, state="active"))
    _settle(base, t, folder, m)
    _drop_intent(base, intent)


def _abort_bootstrap(base, t, intent, folder, m):
    root = base / store.PUB
    require((m is None or m.state == "PREPARED") and not present(base / store.RECEIPTS),
            "abort_after_commit")
    for path in ("current.yaml", "applied_history.yaml", "id_registry.yaml", "id_allocations.jsonl"):
        require(not present(root / path), "abort_after_commit")
    for binding in (local_binding(base) if present(base / LOCAL) else None,
                    external_binding(t) if present(t / EXTERNAL) else None):
        if binding:
            require(binding["state"] == "initializing" and
                    binding["library_id"] == intent["library_id"], "abort_after_commit")
    if intent["phase"] != "aborting":
        intent = _phase(base, intent, "aborting")
    if m:
        store.remove_claims(root, m.owned_claims, m.job_id, m.library_id, set())
        seed = _seed_path(root, m.seed_sha256)
        if present(seed) and not m.reused_existing_seed:
            require(fs.sha256_file(seed) == m.seed_sha256, "seed_digest")
            fs.durable_unlink(seed)
    # Keep the manifest until all claimed parent directories have been removed.
    # An empty unrelated directory is not evidence that we own it.
    if m:
        parents = {root / "seeds"}
        for c in m.owned_claims:
            parent = (root / c["target"]).parent
            while parent != root:
                parents.add(parent)
                parent = parent.parent
        for path in sorted(parents, key=lambda p: -len(p.parts)):
            if present(path):
                require(path.is_dir() and not entries(path), "unowned_bootstrap_residue")
                path.rmdir()
                fs.fsync_parent_directory(path)
    require(all(p == base / LOCAL for p in entries(root)), "unowned_bootstrap_residue")
    if folder:
        shutil.rmtree(folder)
        fs.fsync_parent_directory(folder)
    if present(base / LOCAL):
        fs.durable_unlink(base / LOCAL)
    if present(root):
        root.rmdir()
        fs.fsync_parent_directory(root)
    if present(t / EXTERNAL):
        fs.durable_unlink(t / EXTERNAL)
    _drop_intent(base, intent)
    return "v1"


def _recover_bootstrap(base, t):
    intent = bootstrap_intent(base, t)
    folders = [p for p in entries(t) if p.name != EXTERNAL] if t.is_dir() else []
    require(len(folders) <= 1, "multiple_transactions")
    folder = folders[0] if folders else None
    m = None
    if folder:
        if present(folder / "manifest.yaml"):
            m = load_v2_manifest(folder)
            _match_bootstrap(m, intent)
        else:
            require(folder.name == ".staging-v2-" + intent["bootstrap_job_id"], "unknown_staging")
    aborting = intent["phase"] == "aborting"
    if not aborting and not folder and present(base / LOCAL) and local_binding(base)["state"] == "active":
        _check_active(base, t, intent["library_id"])
        row = store.verify_static(base)
        require(row["kind"] == "bootstrap" and row["generation_id"] == "G1"
                and row["seed_sha256"] == intent["seed_sha256"]
                and row["job_id"] == intent["bootstrap_job_id"], "bootstrap_proof")
        _drop_intent(base, intent)
        return "v2_active"
    rel = intent["seed_snapshot_relpath"]
    if rel and (not aborting or present(base / rel)):
        require(present(base / rel) and fs.sha256_file(base / rel) == intent["seed_sha256"],
                "seed_digest")
    if aborting:
        return _abort_bootstrap(base, t, intent, folder, m)
    # A recorded milestone is a lower bound, not a reason to ignore newer disk evidence.
    if intent["phase"] != "intent_recorded" or present(base / LOCAL) or folder:
        require(present(t / EXTERNAL), "lost_external_binding")
    if intent["phase"] in ("local_bound", "prepared") or folder:
        require(present(base / LOCAL), "lost_local_binding")
    if intent["phase"] == "prepared":
        require(m and not folder.name.startswith(".staging-"), "lost_prepared")
    if m and m.state == "COMMITTED":
        _finish_bootstrap(base, t, intent, folder, m)
        return "v2_active"
    return _abort_bootstrap(base, t, intent, folder, m)


def _allocation(root, m):
    disk = (root / "id_allocations.jsonl").read_bytes()
    if store.watermark(disk) == m.ledger_watermark:
        store.validate_prefix(disk, _row(m))
        suffix = store.ledger_bytes(m.allocated_ids)
        require(disk.endswith(suffix) and store.sha(disk[:len(disk)-len(suffix)]) == m.prev_sha256,
                "allocation_prefix")
        return disk, True
    require(not m.allocation_committed and
            (m.state == "PREPARED" or m.rollback_mode == "unallocated_prepared")
            and store.sha(disk) == m.prev_sha256 and
            store.watermark(disk + store.ledger_bytes(m.allocated_ids)) == m.ledger_watermark,
            "allocation_lost")
    return disk, False


def _apply_registry(root, ledger, allocated_ids):
    ids = [json.loads(line)["doc_id"] for line in ledger.splitlines()]
    registry = read(root / "id_registry.yaml")
    if registry != {"ids": ids}:
        require(allocated_ids and registry == {"ids": ids[:-len(allocated_ids)]}, "registry_damage")
        fs.durable_write_yaml(root / "id_registry.yaml", {"ids": ids})
    return ids


def _legacy_rollback(base, cfg, folder, m):
    root = base / store.PUB
    ledger, allocated = _allocation(root, m)
    _stop_recorded(base, cfg, m)
    if m.state != "ROLLBACKING":
        m = transition(folder, m, "ROLLBACKING", allocation_committed=allocated,
                       rollback_mode="allocated" if allocated else "unallocated_prepared")
    ids = _apply_registry(root, ledger, m.allocated_ids if allocated else [])
    finished = replace(m, state="ROLLED_BACK", ledger_watermark=store.watermark(ledger),
                       allocated_ids=m.allocated_ids if allocated else [])
    store.verify_static(base, pending=_row(finished))
    references = set()
    for row in store.history_rows(root):
        references.update(store.verify_generation(root, row, ids))
    store.remove_claims(root, m.owned_claims, m.job_id, m.library_id, references)
    return transition(folder, m, "ROLLED_BACK", ledger_watermark=finished.ledger_watermark,
                      allocated_ids=finished.allocated_ids)


def prepare_manifest(base, kind, doc):
    with PUBLISH_STATE_LOCK:
        return _prepare_manifest(base, kind, doc)


def _prepare_manifest(base, kind, doc):
    require(kind in store.ACCEPTED_KINDS and token(doc), "invalid_operation")
    root = base / store.PUB
    row = store.verify_static(base, strict_accepted=True)
    ledger = (root / "id_allocations.jsonl").read_bytes()
    ids = store._verify_registry(root, ledger)
    res = store.reservation_bytes(root)
    history = store.history_rows(root)
    gens = [store.number(h["generation_id"], "G") for h in history]
    seen = {h["job_id"] for h in history}
    for area in ("accepted", "terminal"):
        seen.update(p.stem for p in entries(base / store.RECEIPTS / area))
    versions, compiles = [], []
    for h in history:
        docs = store.generation(root, h)["documents"]
        if doc in docs:
            versions.append(store.number(docs[doc]["doc_version_id"], "V"))
        if doc in docs and "compile_id" in docs[doc]:
            compiles.append(store.number(docs[doc]["compile_id"], "C"))
    for line in res.splitlines():
        entry = json.loads(line)
        seen.add(entry["job_id"])
        gens.append(store.number(entry["generation_id"], "G"))
        if entry["doc_id"] == doc and entry["doc_version_id"]:
            versions.append(store.number(entry["doc_version_id"], "V"))
        if entry["doc_id"] == doc and entry["compile_id"]:
            compiles.append(store.number(entry["compile_id"], "C"))
    if kind == "upload":
        require(doc not in ids, "doc_id_reused")
    else:
        require(doc in docs and docs[doc]["status"] != "deleted", "document_missing")
    seq = max(map(store.parsed_job_seq, seen), default=0) + 1
    require(seq <= store.MAX_JOB_SEQ, "sequence_exhausted")
    job = f"j{seq:012d}_{secrets.token_hex(8)}"
    gen = "G" + str(max(gens) + 1)
    version = compile_id = None
    if kind == "upload":
        version, compile_id = "V1", "C1"
    elif kind != "delete":
        version = (f"V{max(versions, default=0) + 1}" if kind == "new_version"
                   else docs[doc]["doc_version_id"])
        compile_id = "C" + str(max(compiles, default=0) + 1)
    allocated = [doc] if kind == "upload" else []
    m = ManifestV2(job, row["library_id"], kind, "PREPARED",
        _claims(job, kind, doc, gen, version, compile_id), allocated, store.sha(ledger),
        store.watermark(ledger + store.ledger_bytes(allocated)), doc_id=doc,
        base_generation_id=row["generation_id"], base_generation_sha256=row["generation_sha256"],
        reserved_generation_id=gen, reserved_doc_version_id=version, reserved_compile_id=compile_id,
        reservation_prev_sha256=store.sha(res), reservation_committed=False,
        sandbox_relpath=job + "/sandbox")
    return _validate(replace(m, reservation_watermark=store.watermark(res + store.reservation_line(_row(m)))))


def _intent_header(base, m):
    return dict(schema_version=2, library_id=m.library_id, job_id=m.job_id,
                transaction_dir=local_binding(base)["bound_transaction_dir"])


def _manifest_digest(m):
    return store.sha(json.dumps(serialize_v2_manifest(m), sort_keys=True).encode())


def write_staging_intent(base, m):
    data = dict(_intent_header(base, m), manifest_sha256=_manifest_digest(m))
    fs.durable_write_yaml(base / STAGING_INTENT, data, no_overwrite=True)


def stage_transaction(base, cfg, m):
    folder = cfg.transaction_dir / m.job_id
    stage = folder.with_name(".staging-v2-" + m.job_id)
    require(not entries_except_binding(cfg.transaction_dir) and not present(base / CLEANUP_INTENT))
    write_staging_intent(base, m)
    fs.durable_write_yaml(stage / "manifest.yaml", serialize_v2_manifest(m), no_overwrite=True)
    fs.durable_publish_directory(stage, folder)
    fs.durable_unlink(base / STAGING_INTENT)
    return folder


def entries_except_binding(t):
    return [p for p in entries(t) if p.name != EXTERNAL]


def _recover_stage(base, cfg, intent):
    folder = cfg.transaction_dir / intent["job_id"]
    stage = folder.with_name(".staging-v2-" + folder.name)
    path = stage if present(stage) else folder
    store.verify_static(base, strict_accepted=True)
    complete = present(path / "manifest.yaml")
    if complete:
        m = load_v2_manifest(path)
        require(m.state == "PREPARED" and manifest_is_extended(m) and m.library_id == intent["library_id"]
                and _manifest_digest(m) == intent["manifest_sha256"])
        require(_prove_active(base, m)[0] == "A")
    temps = [p for p in entries(path) if p.name != "manifest.yaml"]
    for p in temps:
        require(re.fullmatch(r"manifest\.yaml\.[\w-]+\.tmp", p.name) and p.is_file() and not redirected(p))
        data = _temporary_content(p)
        if data is not None:
            require(isinstance(data, dict) and set(data) == LEGACY | EXTENDED and
                    _manifest_digest(_validate(ManifestV2(**data)))
                    == intent["manifest_sha256"], "staging_conflict")
    require(path == stage or complete or not present(folder), "missing_manifest")
    for p in temps:
        fs.durable_unlink(p)
    if path == stage:
        if complete:
            fs.durable_publish_directory(stage, folder)
        else:
            stage.rmdir()
            fs.fsync_parent_directory(stage)
    fs.durable_unlink(base / STAGING_INTENT)


def _verify_allocation_boundary(alloc_disk, m):
    suffix = store.ledger_bytes([m.doc_id] if m.kind == "upload" else [])
    before = alloc_disk[:len(alloc_disk)-len(suffix)]
    require(alloc_disk.endswith(suffix) and store.sha(before) == m.prev_sha256
            and store.watermark(alloc_disk) == m.ledger_watermark, "allocation_boundary")
    return before


def _boundary(root, m):
    """Admit only physical prefixes of allocation -> registry -> reservation -> flags."""
    _validate(m)
    alloc = store.safe_path(root, "id_allocations.jsonl").read_bytes()
    res = store.reservation_bytes(root)
    upload = m.kind == "upload"
    reserved = store.sha(res) != m.reservation_prev_sha256
    new_alloc = upload and store.sha(alloc) != m.prev_sha256
    behind = None
    if new_alloc or not upload:
        old = _verify_allocation_boundary(alloc, m)
        if new_alloc and not reserved and m.state in {"PREPARED", "ROLLBACKING"} and (
                read(store.safe_path(root, "id_registry.yaml")) != {"ids": [
                    json.loads(line)["doc_id"] for line in alloc.splitlines()]}):
            behind = old
    else:
        expected = alloc if m.state == "ROLLED_BACK" else alloc + store.ledger_bytes([m.doc_id])
        require(not reserved and store.watermark(expected) == m.ledger_watermark, "allocation_lost")
    store._verify_registry(root, alloc if behind is None else behind)
    if reserved:
        require(m.reserved_generation_id and
                store.watermark(res) == m.reservation_watermark and
                store.sha(store.reservation_previous(res, _row(m))) == m.reservation_prev_sha256,
                "reservation_boundary")
    else:
        require(all(json.loads(line)["job_id"] != m.job_id for line in res.splitlines()))
        expected = res if m.state == "ROLLED_BACK" else res + store.reservation_line(_row(m))
        require(store.watermark(expected) == m.reservation_watermark, "reservation_lost")
    point = "C" if reserved else "B" if new_alloc else "A"
    if m.state != "PREPARED":
        require((m.allocation_committed, m.reservation_committed) ==
                (point != "A", point == "C"), "invalid_boundary")
    finished = replace(m, state="ROLLED_BACK", allocation_committed=point != "A",
        reservation_committed=reserved, rollback_mode="allocated" if point != "A" else "unallocated_prepared",
        ledger_watermark=store.watermark(alloc), reservation_watermark=store.watermark(res),
        allocated_ids=[m.doc_id] if new_alloc else [], error_code=m.error_code or "interrupted")
    if not reserved:
        finished = replace(finished, reserved_generation_id=None, reserved_doc_version_id=None,
                           reserved_compile_id=None, owned_claims=[])
    return point, finished, behind


def _temporary_content(path):
    require(not redirected(path) and path.is_file(), "receipt_tmp_conflict")
    payload = path.read_bytes()
    if not payload.strip():
        return None
    try:
        data = parse_yaml(payload)
    except PublishError as exc:
        if str(exc) == "invalid_yaml":
            return None
        raise
    require(isinstance(data, dict), "receipt_tmp_conflict")
    return data


def _receipt_temps(base, m, row):
    temps = []
    for name in ("accepted", "terminal"):
        expected = row if name == "terminal" else dict(schema_version=2, job_id=m.job_id,
            kind=m.kind, library_id=m.library_id, state="ACCEPTED")
        dest = base / store.RECEIPTS / name / (m.job_id + ".yaml")
        if present(dest):
            require(read(dest) == expected, "receipt_mismatch")
        for p in entries(dest.parent):
            if p.name.startswith(dest.name + ".") and p.suffix == ".tmp":
                require(_temporary_content(p) in (None, expected), "receipt_tmp_conflict")
                temps.append(p)
    return temps


def _prove_active(base, m):
    root = base / store.PUB
    history = store.history_rows(root)
    if m.state == "COMMITTED" and _row(m) in history[:-1]:
        # A superseded manifest proves only its own two prefixes. The full suffix
        # must already have independent receipts, with current still at the tip.
        _validate(m)
        row = _row(m)
        require(present(_receipt(base, m)), "receipt_missing")
        alloc = store.safe_path(root, "id_allocations.jsonl").read_bytes()
        _verify_allocation_boundary(store.checked_prefix(alloc, m.ledger_watermark), m)
        require(store.sha(store.reservation_previous(store.reservation_bytes(root), row))
                == m.reservation_prev_sha256, "reservation_boundary")
        temps = _receipt_temps(base, m, row)
        current = store.verify_static(base, allowed_tmp=temps, strict_accepted=True)
        return "C", m, None, current, temps
    point, finished, behind = _boundary(root, m)
    row = _row(m if m.state == "COMMITTED" else _validate(finished))
    ahead = None
    if m.state == "COMMITTED":
        if row in history:
            require(history.count(row) == 1 and history.index(row) >= 1)
        else:
            require(not (m.publish_applied or m.cleanup_verified or m.receipt_persisted)
                    and not present(_receipt(base, m)), "lost_commit_evidence")
            ahead = row
    else:
        require((m.base_generation_id, m.base_generation_sha256) ==
                (history[-1]["generation_id"], history[-1]["generation_sha256"]), "wrong_base")
        require(m.state == "ROLLED_BACK" or not present(_receipt(base, m)), "premature_receipt")
    temps = _receipt_temps(base, m, row)
    require(not m.receipt_persisted or present(_receipt(base, m)), "receipt_missing")
    current = store.verify_static(base, pending=row, allowed_tmp=temps, ahead=ahead,
                                  registry_behind=behind, strict_accepted=True)
    return point, finished, behind, current, temps


def allocate(base, folder, m):
    root = base / store.PUB
    require(m.state == "PREPARED" and load_v2_manifest(folder) == m and _prove_active(base, m)[0] == "A")
    if m.kind == "upload":
        path = root / "id_allocations.jsonl"
        ledger = path.read_bytes() + store.ledger_bytes(m.allocated_ids)
        store.append_ledger(path, ledger)
        _apply_registry(root, ledger, m.allocated_ids)
    store.append_ledger(root / store.RESERVATIONS, store.reservation_bytes(root) + store.reservation_line(_row(m)))
    require(_prove_active(base, m)[0] == "C")
    # A synchronous DELETE has no process and never queues a scheduled worker.
    state = "RUNNING" if m.kind == "delete" else "SCHEDULED"
    return transition(folder, m, state, allocation_committed=True, reservation_committed=True)


def _forward_commit(base, m):
    require(manifest_is_extended(m) and m.state == "COMMITTED")
    root = base / store.PUB
    row = _row(m)
    with PUBLISH_STATE_LOCK:
        current = _prove_active(base, m)[3]
        history = store.history_rows(root)
        if row in history:
            return
        if current != row:
            fs.durable_write_yaml(root / "current.yaml", row)
        fs.durable_write_bytes(root / "applied_history.yaml", store.encode(history + [row]))


def _verify_legacy_rollback_eligibility(base, m):
    root = base / store.PUB
    require(not manifest_is_extended(m) and m.kind not in {"bootstrap", "new_version"}
            and not m.owned_claims and not any(present(base / n) for n in (STAGING_INTENT, CLEANUP_INTENT))
            and not store.reservation_bytes(root), "legacy_evidence_conflict")
    ledger, allocated = _allocation(root, m)
    finished = replace(m, state="ROLLED_BACK", ledger_watermark=store.watermark(ledger),
                       allocated_ids=m.allocated_ids if allocated else [])
    row = _row(finished)
    temps = _receipt_temps(base, m, row)
    require(m.state == "ROLLED_BACK" or not present(_receipt(base, m)))
    registry = read(root / "id_registry.yaml")
    behind = None
    if store.ledger_bytes(registry["ids"]) != ledger:
        require(allocated and m.allocated_ids and m.kind == "upload")
        behind = _verify_allocation_boundary(ledger, m)
    store.verify_static(base, pending=row, registry_behind=behind, allowed_tmp=temps, strict_accepted=True)
    return temps


def _scan_strict_v2_survivors(base, doc_id):
    scan_orphans(base, doc_id)


def stop_v2_recorded_process(base, cfg, m):
    if not m.process:
        if m.kind in PROCESS_KINDS and m.state != "PREPARED":
            _scan_strict_v2_survivors(base, m.doc_id)
        return
    identity = processes.ProcessIdentity(**m.process)
    require(canonical(identity.cwd) == canonical(base), "foreign_process")
    try:
        root = psutil.Process(identity.pid)
        status = processes.verify_process_identity(identity).status
        if status == "process_gone":
            return _scan_strict_v2_survivors(base, m.doc_id)

        def check_birth(proc, born):
            require(abs(proc.create_time() - born) <= processes.CREATE_TIME_TOLERANCE_SECONDS,
                    "identity_mismatch")

        require(status == "verified", "identity_mismatch")
        check_birth(root, identity.create_time)
        handles = []
        for child in root.children(recursive=True):
            try:
                handles.append((child, child.create_time()))
            except psutil.NoSuchProcess:
                continue
        handles.append((root, identity.create_time))

        def signal_captured(targets, *, force):
            # Preserve descendants-first order even when wait_procs reorders survivors.
            for proc, born in handles:
                if proc not in targets:
                    continue
                check_birth(psutil.Process(identity.pid), identity.create_time)
                try:
                    if proc is not root:
                        check_birth(psutil.Process(proc.pid), born)
                    if force:
                        proc.kill()
                    else:
                        proc.terminate()
                except psutil.NoSuchProcess:
                    if proc is root:
                        raise

        grace = cfg.termination_grace_seconds
        captured = [p for p, _ in handles]
        signal_captured(captured, force=False)
        _, alive = psutil.wait_procs(captured, timeout=grace)
        if alive:
            signal_captured(alive, force=True)
            _, alive = psutil.wait_procs(alive, timeout=grace)
            require(not alive, "survivors_remaining")
    except psutil.NoSuchProcess:
        pass
    except psutil.Error:
        raise PublishError("process_unconfirmed") from None
    _scan_strict_v2_survivors(base, m.doc_id)


def _safe_remove(path):
    # The caller proved ownership. Recheck the path after each Windows sharing delay.
    for attempt in range(6):
        if attempt:
            require(not any(redirected(parent) for parent in path.parents), "unsafe_cleanup")
        require(not redirected(path) and path.is_dir(), "unsafe_cleanup")
        for p in path.rglob("*"):
            require(not redirected(p), "unsafe_cleanup")
        try:
            shutil.rmtree(path)
            break
        except PermissionError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.01 * 2 ** attempt)
    fs.fsync_parent_directory(path)
    require(not present(path), "cleanup_failed")


def _delete_with_intent(base, intent, paths):
    # Caller owns exactly one acquisition. The durable intent outlives the in-memory lease.
    key = canonical(base)
    require(key not in _CLEANING and read(base / CLEANUP_INTENT) == intent)
    _CLEANING[key] = intent
    PUBLISH_STATE_LOCK.release()
    try:
        try:
            for path in paths:
                _safe_remove(path)
        finally:
            PUBLISH_STATE_LOCK.acquire()
        require(read(base / CLEANUP_INTENT) == intent)
        fs.durable_unlink(base / CLEANUP_INTENT)
    finally:
        _CLEANING.pop(key, None)


def _finish_quarantine(base, t, intent):
    job = intent["job_id"]
    row = intent["row"]
    require(row["job_id"] == job and row["kind"] != "bootstrap" and
            read(base / store.RECEIPTS / "terminal" / (job + ".yaml")) == row, "wrong_receipt")
    store.verify_static(base, strict_accepted=True)
    folder, path = t / job, t / intent["name"]
    if present(folder):
        m = load_v2_manifest(folder)
        require(_row(m) == row and m.cleanup_verified and not present(path), "invalid_quarantine")
        fs.durable_publish_directory(folder, path)
    if present(path) and present(path / "manifest.yaml"):
        require(_row(load_v2_manifest(path)) == row, "foreign_quarantine")
    _delete_with_intent(base, intent, [path] if present(path) else [])


def _cleanup_objects(base, m, existing):
    root = base / store.PUB
    targets = []
    references = set()
    ids = read(root / "id_registry.yaml")["ids"]
    for row in store.history_rows(root):
        references.update(store.verify_generation(root, row, ids))
    valid = {}
    for claim in reversed(m.owned_claims):
        for field in ("building", "target"):
            rel = claim[field]
            item = dict(claim_slot=claim["claim_slot"], field=field, path=rel)
            valid[rel] = item
            path = store.safe_path(root, rel)
            if not present(path):
                continue
            require(m.reservation_committed and rel not in references, "object_referenced")
            if not existing or present(path / ".owner.yaml"):
                store._check_owner(path, dict(job_id=m.job_id, library_id=m.library_id,
                                   claim_slot=claim["claim_slot"]), field == "building")
            targets.append(item)
    if existing:
        prior = existing["targets"]
        require(existing["job_id"] == m.job_id and isinstance(prior, list) and prior
                and all(item == valid.get(item["path"]) and item["path"] not in references
                        for item in prior) and all(x in prior for x in targets)
                and len({x["path"] for x in prior}) == len(prior), "wrong_cleanup_targets")
    elif targets:
        existing = dict(_intent_header(base, m), phase="object_cleanup", targets=targets)
        fs.durable_write_yaml(base / CLEANUP_INTENT, existing, no_overwrite=True)
    if existing:
        _delete_with_intent(base, existing, [store.safe_path(root, x["path"]) for x in targets])


def _rollback(base, cfg, folder, m, code="interrupted"):
    if not manifest_is_extended(m):
        for p in _verify_legacy_rollback_eligibility(base, m):
            fs.durable_unlink(p)
        return _legacy_rollback(base, cfg, folder, m)
    point, finished, behind, _, temps = _prove_active(base, m)
    existing = read(base / CLEANUP_INTENT) if present(base / CLEANUP_INTENT) else None
    require(not existing or m.state == "ROLLBACKING" and existing["phase"] == "object_cleanup")
    stop_v2_recorded_process(base, cfg, m)
    for p in temps:
        fs.durable_unlink(p)
    if m.state != "ROLLBACKING":
        m = transition(folder, m, "ROLLBACKING", rollback_mode=finished.rollback_mode,
                       allocation_committed=point != "A", reservation_committed=point == "C",
                       error_code=(code if m.kind in PROCESS_KINDS and code == "invalid_ontology"
                                   else v1.public_doc_error_code(code)))
    if behind is not None:
        require(point == "B" and m.kind == "upload")
        root = base / store.PUB
        _apply_registry(root, (root / "id_allocations.jsonl").read_bytes(), m.allocated_ids)
    _prove_active(base, m)
    _cleanup_objects(base, m, existing)
    return transition(folder, m, "ROLLED_BACK", **{k:getattr(finished, k) for k in (
        "allocated_ids", "ledger_watermark", "reservation_watermark", "reserved_generation_id",
        "reserved_doc_version_id", "reserved_compile_id", "owned_claims")})


def verify_online_active(base, cfg):
    with PUBLISH_STATE_LOCK:
        lease = _CLEANING.get(canonical(base))
        ev = classify_v2_evidence(base, cfg, allow_concurrent_quarantine_deletion=bool(
            lease and lease["phase"] == "quarantine_cleanup"))
        require(ev.mode == "v2_active" and not ev.staging and not ev.probes and ev.cleanup == lease
                and len(ev.folders) <= 1, "pending_recovery")
        if not ev.folders:
            return store.verify_static(base, strict_accepted=True), None, bool(lease)
        m = load_v2_manifest(ev.folders[0])
        require(manifest_is_extended(m) and ev.folders[0].name == m.job_id, "pending_recovery")
        if lease:
            require(m.job_id == lease["job_id"] and m.state == "ROLLBACKING")
        return _prove_active(base, m)[3], m, True


def cleanup_intake(cfg, paths=None):
    directory = cfg.upload_intake_dir
    paths = entries(directory) if paths is None else paths
    for p in paths:
        require(p.parent == directory and p.is_dir() and not redirected(p) and
                re.fullmatch(r"\.staging-[\w-]+", p.name) and all(
                    f.is_file() and not redirected(f) for f in entries(p)), "unknown_intake")
    for p in paths:
        _safe_remove(p)


def recover_library(base, cfg, *, terminal_only=False):
    """Only a caller holding the two library locks can perform restart recovery."""
    with PUBLISH_STATE_LOCK:
        ev = classify_v2_evidence(base, cfg)
        t = cfg.transaction_dir
        if ev.probes:
            require(not terminal_only and not ev.folders and not ev.staging and not ev.cleanup, "probe_pending")
            if ev.mode == "v2_active":
                store.verify_static(base, strict_accepted=True)
            for p in ev.probes:
                fs.durable_unlink(p)
        if ev.mode == "v1":
            return ev.mode
        if ev.mode == "v2_initializing_orphan_seed":
            require(not terminal_only, "bootstrap_pending")
            for seed in (base / ".runtime").glob("bootstrap-seed-*.yaml"):
                fs.durable_unlink(seed)
            return evaluate_library_mode(base, cfg)
        if ev.mode == "v2_initializing":
            require(not terminal_only, "bootstrap_pending")
            return _recover_bootstrap(base, t)
        if ev.staging:
            require(not terminal_only, "staging_pending")
            _recover_stage(base, cfg, ev.staging)
        if ev.cleanup and ev.cleanup["phase"] == "quarantine_cleanup":
            _finish_quarantine(base, t, ev.cleanup)
        folders = entries_except_binding(t)
        require(len(folders) <= 1, "multiple_transactions")
        for folder in folders:
            m = load_v2_manifest(folder)
            require(m.kind != "bootstrap", "bootstrap_missing_intent")
            if m.state not in TERMINAL:
                require(not terminal_only, "active_transaction")
                m = _rollback(base, cfg, folder, m)
            elif m.state == "COMMITTED":
                _forward_commit(base, m)
            elif manifest_is_extended(m):
                _prove_active(base, m)
            else:
                _verify_legacy_rollback_eligibility(base, m)
            _settle(base, t, folder, m)
        store.verify_static(base, strict_accepted=True)
        if not terminal_only:
            cleanup_intake(cfg)
        return "v2_active"
