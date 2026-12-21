"""Publication journal and restart engine. No online v2 writer is enabled here."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
import json
import re
import secrets
import shutil

import psutil

from api import compile_transactions as v1, durable_fs as fs, process_tree as processes
from api import publish_store as store
from api.publish_binding import (
    INTENT, LOCAL, EXTERNAL, PublishError, bootstrap_intent, canonical, digest_ok,
    entries, evaluate_library_mode, external_binding, local_binding, parse_yaml, present, read, require,
    token,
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


def _validate(m):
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
        require(m.process is None and m.state not in ("SCHEDULED", "RUNNING"), "invalid_process")
    elif m.state in ("RUNNING", "COMMITTED"):
        require(m.process is not None, "missing_process")
    if m.process is not None:
        require(m.state not in ("SCHEDULED", "PREPARED"), "unexpected_process")
        record = v1._parse_process(m.process)
        require(record and record.command_fingerprint == f"scripts.compile|{m.doc_id}"
                and Path(record.cwd).is_absolute() and record.executable, "invalid_process")
    return m


def load_v2_manifest(folder):
    try:
        data = read(folder / "manifest.yaml")
        require(set(data) == {f.name for f in fields(ManifestV2)}, "invalid_manifest_fields")
        m = _validate(ManifestV2(**data))
        quarantine = re.fullmatch(
            rf"\.cleanup-v2-{re.escape(m.library_id[:12])}-{re.escape(m.job_id)}-[a-f0-9]+",
            folder.name)
        require(folder.name == m.job_id or
                (folder.name == ".staging-v2-" + m.job_id and m.kind == "bootstrap"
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
    require(state in V2_ALLOWED_TRANSITIONS_BY_KIND[m.kind][m.state]
            and load_v2_manifest(folder) == m, "illegal_transition")
    updated = _validate(replace(m, state=state, **changes))
    fs.durable_write_yaml(folder / "manifest.yaml", asdict(updated))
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
                    if proc.name().lower() in ("", "registry", "memcompression", "lsaiso.exe",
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
        fs.durable_write_yaml(staging / "manifest.yaml", asdict(m), no_overwrite=True)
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
    return dict(schema_version=2, library_id=m.library_id, job_id=m.job_id, kind=m.kind,
                state=m.state, generation_id=m.generation_id if committed else None,
                generation_sha256=m.generation_sha256 if committed else None,
                seed_sha256=m.seed_sha256 if committed else None,
                allocated_ids=m.allocated_ids, ledger_watermark=m.ledger_watermark)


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
    temps = [p for p in entries(dest.parent) if p.name.startswith(dest.name + ".")
             and p.suffix == ".tmp" and p.is_file() and not redirected(p)]
    require(not temps or (not m.cleanup_verified and folder.name == m.job_id),
            "unexpected_terminal_tmp")
    store.verify_static(base, pending=row, allowed_tmp=temps)
    exists = present(dest)
    if exists:
        require(read(dest) == row, "receipt_mismatch")
        # Check every sibling before deleting any. A parsed scalar is also
        # conflicting evidence, even though it isn't a receipt mapping.
        for temp in temps:
            payload = temp.read_bytes()
            if not payload.strip():
                continue
            try:
                candidate = parse_yaml(payload)
            except PublishError as exc:
                if str(exc) == "invalid_yaml":
                    continue  # torn write
                raise PublishError("receipt_tmp_conflict") from exc
            require(candidate == row, "receipt_tmp_conflict")
    else:
        require(not m.receipt_persisted and not m.cleanup_verified, "receipt_missing")
    for p in temps:
        fs.durable_unlink(p)
    if not exists:
        fs.durable_write_yaml(dest, row, no_overwrite=True)
    if not m.cleanup_verified:
        m = replace(m, publish_applied=m.state == "COMMITTED", receipt_persisted=True,
                    cleanup_verified=True)
        fs.durable_write_yaml(folder / "manifest.yaml", asdict(m))
    verify_terminal(base, t, folder, m)
    _quarantine(folder, m)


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


def _rollback(base, cfg, folder, m):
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


def _forward_commit(base, m):
    root = base / store.PUB
    ledger = (root / "id_allocations.jsonl").read_bytes()
    row = _row(m)
    store.check_row(row, m.library_id, ledger)
    history = store.history_rows(root)
    if row in history:
        return  # Already applied, possibly superseded. Never rewind current.
    require(not m.publish_applied and not m.cleanup_verified and not m.receipt_persisted,
            "lost_commit_evidence")
    _allocation(root, m)
    ids = _apply_registry(root, ledger, m.allocated_ids)
    store.verify_generation(root, row, ids)
    current = read(root / "current.yaml")
    require(current in (history[-1], row) and all(
        r["generation_id"] != m.generation_id and r["job_id"] != m.job_id for r in history))
    if current != row:
        fs.durable_write_yaml(root / "current.yaml", row)
    fs.durable_write_bytes(root / "applied_history.yaml", store.encode(history + [row]))


def recover_library(base, cfg, *, terminal_only=False):
    """Caller holds the library and transaction locks. S1 always precedes mutation."""
    mode = evaluate_library_mode(base, cfg)
    t = cfg.transaction_dir
    if mode == "v1":
        return mode
    if mode == "v2_initializing_orphan_seed":
        require(not terminal_only, "bootstrap_pending")
        for seed in (base / ".runtime").glob("bootstrap-seed-*.yaml"):
            fs.durable_unlink(seed)
        return evaluate_library_mode(base, cfg)
    if mode == "v2_initializing":
        require(not terminal_only, "bootstrap_pending")
        return _recover_bootstrap(base, t)
    folders = [p for p in entries(t) if p.name != EXTERNAL]
    require(len(folders) <= 1, "multiple_transactions")
    for folder in folders:
        m = load_v2_manifest(folder)
        require(m.kind != "bootstrap", "bootstrap_missing_intent")
        if m.state not in TERMINAL:
            require(not terminal_only, "active_transaction")
            m = _rollback(base, cfg, folder, m)
        if m.state == "COMMITTED":
            _forward_commit(base, m)
        _settle(base, t, folder, m)
    store.verify_static(base)
    return "v2_active"
