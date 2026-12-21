"""Read-only admission and bidirectional library ownership. Callers own both locks."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from typing import Literal

import yaml

from api import compile_transactions as v1
from api import durable_fs as fs
from api.runtime_guard import (
    CompileRuntimeConfig, library_locks, load_compile_runtime_config, overlaps, realpath_norm,
    redirected, validate_transaction_dir,
)

EXTERNAL = "library-binding.yaml"
INTENT = ".runtime/publish-bootstrap-intent.yaml"
LOCAL = "meta/published/binding.yaml"


class PublishError(RuntimeError):
    """Only stable, non-sensitive codes cross the CLI / HTTP boundary."""


def require(condition, code="publish_corrupt"):
    if not condition:
        raise PublishError(code)


def token(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value)
            is not None and not value.endswith(".") and not PureWindowsPath(value).is_reserved())


def digest_ok(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


class _UniqueLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        require(len(result) == len(node.value), "duplicate_yaml_key")
        return result


def parse_yaml(payload):
    try:
        return yaml.load(payload, Loader=_UniqueLoader)
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        raise PublishError("invalid_yaml") from None


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    require(not redirected(path), "redirected_evidence")
    return True


def entries(path):
    if not present(path):
        return []
    require(path.is_dir(), "not_a_directory")
    return sorted(path.iterdir())


def read(path):
    require(not redirected(path), "redirected_evidence")
    data = parse_yaml(path.read_bytes())
    require(isinstance(data, dict), "invalid_mapping")
    return data


def canonical(path):
    return str(realpath_norm(path))


def _absolute(raw):
    cls = PureWindowsPath if os.name == "nt" else PurePosixPath
    return isinstance(raw, str) and raw.strip() and "\0" not in raw and cls(raw).is_absolute()


def _header(data):
    require(type(data.get("schema_version")) is int and data["schema_version"] == 2
            and token(data.get("library_id")), "invalid_binding")


def external_binding(t):
    data = read(t / EXTERNAL)
    _header(data)
    state = data.get("state")
    require(_absolute(data.get("bound_base_dir")), "invalid_binding")
    fields = {"schema_version", "library_id", "bound_base_dir", "state"}
    if state == "active":
        if "last_rebind_operation_id" in data:
            require(token(data["last_rebind_operation_id"]), "invalid_binding")
            fields.add("last_rebind_operation_id")
    else:
        require(state in ("initializing", "rebinding_target") and
                token(data.get("operation_id")), "invalid_binding")
        fields.add("operation_id")
        if state == "rebinding_target":
            require(_absolute(data.get("from")), "invalid_binding")
            fields.add("from")
    require(set(data) == fields, "invalid_binding")
    return data


def local_binding(base):
    data = read(base / LOCAL)
    _header(data)
    fields = {"schema_version", "library_id", "bound_transaction_dir", "state"}
    require(_absolute(data.get("bound_transaction_dir"))
            and data.get("state") in ("initializing", "active"), "invalid_binding")
    if "rebind_intent" in data:
        fields.add("rebind_intent")
        op = data["rebind_intent"]
        require(data["state"] == "active" and isinstance(op, dict)
                and set(op) == {"operation_id", "library_id", "from", "to", "phase"}
                and op["library_id"] == data["library_id"] and token(op["operation_id"])
                and _absolute(op["from"]) and _absolute(op["to"])
                and op["phase"] in ("intent_recorded", "local_switched"), "invalid_rebind")
        key = "from" if op["phase"] == "intent_recorded" else "to"
        require(data["bound_transaction_dir"] == op[key], "invalid_rebind")
    require(set(data) == fields, "invalid_binding")
    return data


def bootstrap_intent(base, t):
    data = read(base / INTENT)
    _header(data)
    require(set(data) == {"schema_version", "phase", "library_id", "operation_id",
                          "bootstrap_job_id", "target_transaction_dir", "seed_mode",
                          "seed_sha256", "seed_snapshot_relpath"}
            and token(data["operation_id"]) and token(data["bootstrap_job_id"])
            and data["phase"] in ("intent_recorded", "external_bound", "local_bound",
                                  "prepared", "aborting")
            and data["seed_mode"] in ("empty", "explicit") and digest_ok(data["seed_sha256"])
            and data["seed_snapshot_relpath"] == (
                f".runtime/bootstrap-seed-{data['operation_id']}.yaml"
                if data["seed_mode"] == "explicit" else None), "invalid_bootstrap_intent")
    require(data["target_transaction_dir"] == canonical(t), "bootstrap_config_drift")
    return data


def _private(base, t):
    runtime = base / ".runtime"
    return (t == runtime / "compile-transactions" and
            not any(redirected(p) for p in (base, runtime, t)))


def _prove_external_v1(base, m):
    raw = m.process.cwd if m.process else None
    code = "foreign_or_unproven_v1_residue"
    require(_absolute(raw) and realpath_norm(raw).is_dir() and
            realpath_norm(raw) == realpath_norm(base), code)
    meta, error = v1._read_doc_meta_safe(base, m.doc_id)
    bound, problem = v1._doc_is_bound(base, m)
    require(not error and not problem, code)
    if (bound or m.state in (v1.TransactionState.SCHEDULED, v1.TransactionState.RUNNING)
            or (meta and "compile_job_id" in meta)
            or (m.published_intake and m.published_intake.published)):
        require(meta and meta.get("compile_job_id") == m.job_id, code)


def _scan(base, t, intent):
    """Even quarantined/staged manifests carry version evidence."""
    old, new = [], []
    for p in sorted(t.iterdir()) if t.is_dir() else []:
        if p.name == EXTERNAL:
            continue
        require(p.is_dir() and not redirected(p), "unknown_transaction_entry")
        isolated = p.name.startswith((".staging-", ".cleanup-"))
        if isolated and not p.name.startswith((".cleanup-v2-", ".staging-v2-")):
            require(_private(base, t), "foreign_or_unproven_v1_residue")
            if present(p / "manifest.yaml"):
                version = read(p / "manifest.yaml").get("schema_version")
                require(type(version) is int and version == 1, "mixed_transaction_versions")
            old.append(p)
            continue
        if intent and p.name == ".staging-v2-" + intent["bootstrap_job_id"]:
            require(not present(t / intent["bootstrap_job_id"]), "duplicate_bootstrap")
            if not present(p / "manifest.yaml"):
                require(all(x.name.startswith("manifest.yaml.") and x.suffix == ".tmp"
                            and x.is_file() and not redirected(x) for x in entries(p)))
                new.append(p)
                continue
        version = read(p / "manifest.yaml").get("schema_version")
        require(type(version) is int and version in (1, 2), "unknown_manifest_schema")
        if version == 1:
            require(not isolated, "mixed_transaction_versions")
            m = v1.load_manifest(p)
            if not _private(base, t):
                _prove_external_v1(base, m)
            old.append(p)
        else:
            new.append(p)
    return old, new


def _classify(base, t):
    validate_transaction_dir(base, t)
    if t.exists() or redirected(t):
        require(t.is_dir(), "invalid_transaction_root")
    published = present(base / "meta/published")
    receipts = present(base / ".runtime/job-receipts")
    intent = bootstrap_intent(base, t) if present(base / INTENT) else None
    seeds = [p for p in (base / ".runtime").glob("bootstrap-seed-*")]
    external = external_binding(t) if present(t / EXTERNAL) else None
    local = local_binding(base) if present(base / LOCAL) else None
    old, new = _scan(base, t, intent)
    if not (published or receipts or intent or external or new):
        if seeds:
            require(not old and all(re.fullmatch(r"bootstrap-seed-[\w-]+\.yaml", p.name)
                                    and p.is_file() and not redirected(p) for p in seeds),
                    "orphan_seed_conflict")
            return "v2_initializing_orphan_seed"
        return "v1"
    require(not old, "mixed_transaction_versions")
    require(intent or not seeds, "orphan_seed_conflict")
    if external:
        require(external["bound_base_dir"] == canonical(base), "foreign_library")
    if local:
        require(local["bound_transaction_dir"] == canonical(t), "binding_config_drift")
        require("rebind_intent" not in local, "rebind_pending")
    if intent:
        require(all(p == base / intent["seed_snapshot_relpath"] for p in seeds
                    if intent["seed_snapshot_relpath"]) and
                (intent["seed_snapshot_relpath"] or not seeds), "orphan_seed_conflict")
        for binding in (local, external):
            if binding:
                require(binding["library_id"] == intent["library_id"], "foreign_library")
        if external:
            require(external["state"] == "active" or
                    (external["state"] == "initializing" and
                     external["operation_id"] == intent["operation_id"]), "invalid_binding")
        require(len(new) <= 1, "multiple_transactions")
        return "v2_initializing"
    require(t.is_dir() and external and local and
            local["state"] == external["state"] == "active" and
            local["library_id"] == external["library_id"], "binding_mismatch")
    if new:
        from api.publish_transactions import load_v2_manifest
        for p in new:
            require(load_v2_manifest(p).library_id == local["library_id"], "foreign_transaction")
    return "v2_active"


def evaluate_library_mode(base_dir, config):
    try:
        return _classify(Path(base_dir), config.transaction_dir)
    except PublishError:
        raise
    except (OSError, ValueError, TypeError, KeyError, v1.TransactionError):
        raise PublishError("manifest_integrity_error") from None


@dataclass(frozen=True)
class BlockingCheckResult:
    status: Literal["clear", "active_transaction", "recovery_required"]
    code: str | None = None
    active_job_ids: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()

    @property
    def has_blocking(self):
        return self.status != "clear"


def has_blocking_transactions(base, config, *, exclude_rebind_op_id=None):
    """Rebind exclusion never suppresses unrelated residue, active jobs or static damage."""
    from api.publish_store import verify_static
    from api.publish_transactions import load_v2_manifest, TERMINAL

    try:
        t = config.transaction_dir
        if exclude_rebind_op_id is None:
            mode = evaluate_library_mode(base, config)
            if mode == "v1":
                active = tuple(m.job_id for m in v1.list_active_manifests(config))
                if active:
                    return BlockingCheckResult("active_transaction", "compile_in_progress", active)
                return BlockingCheckResult("clear")
            require(mode == "v2_active", "bootstrap_pending")
        else:
            local = local_binding(base)
            op = local.get("rebind_intent", {})
            require(op.get("operation_id") == exclude_rebind_op_id
                    and local["bound_transaction_dir"] == canonical(t)
                    and _active_owner(base, t, local["library_id"]), "rebind_mismatch")
            _check_runtime_residue(base)
        verify_static(base)
        jobs = [load_v2_manifest(p) for p in entries(t) if p.name != EXTERNAL]
        require(len(jobs) <= 1 and not any(m.state in TERMINAL for m in jobs),
                "pending_recovery")
        if jobs:
            return BlockingCheckResult("active_transaction", "compile_in_progress",
                                       tuple(m.job_id for m in jobs))
        return BlockingCheckResult("clear")
    except Exception as exc:
        reason = str(exc) if isinstance(exc, PublishError) else "publish_corrupt"
        return BlockingCheckResult("recovery_required", reason, blockers=(reason,))


def _active_owner(base, t, library):
    ext = external_binding(t)
    return (ext["state"] == "active" and ext["library_id"] == library
            and ext["bound_base_dir"] == canonical(base))


def _check_runtime_residue(base):
    require(not present(base / INTENT) and not list((base / ".runtime").glob("bootstrap-seed-*"))
            and not any(v1.find_orphan_compiling_docs(base)), "blocking_residue")


def _clear_rebind(base, local):
    fs.durable_write_yaml(base / LOCAL, {k: v for k, v in local.items() if k != "rebind_intent"})


def _abort_rebind(base, cfg, target, local, op):
    require(op and op["phase"] == "intent_recorded", "abort_not_permitted")
    check = has_blocking_transactions(base, cfg, exclude_rebind_op_id=op["operation_id"])
    require(not check.has_blocking, "rebind_blocked")
    # T2 is deliberately unlocked. Observe only its formal binding, never its temp files.
    try:
        other = external_binding(target)
    except FileNotFoundError:
        pass
    else:
        require(other["library_id"] != local["library_id"],
                "reservation_exists" if other.get("operation_id") == op["operation_id"]
                else "reservation_mismatch")
    _clear_rebind(base, local)


def rebind(base, source, target, *, abort=False):
    from dataclasses import replace
    from api.publish_store import verify_static

    cfg = load_compile_runtime_config(base)
    source, target = (p if p.is_absolute() else base / p for p in (source, target))
    old, new = [validate_transaction_dir(base, p) for p in (source, target)]
    require(not overlaps(old, new), "overlapping_transaction_directories")
    cfg = replace(cfg, transaction_dir=source)
    with library_locks(base, *([source] if abort else [source, target])):
        require([validate_transaction_dir(base, p) for p in (source, target)] == [old, new],
                "directory_changed")
        local = local_binding(base)
        library = local["library_id"]
        op = local.get("rebind_intent")
        require(local["state"] == "active", "library_not_active")
        if op:
            require(op["from"] == str(old) and op["to"] == str(new), "wrong_rebind")
        if abort:
            return _abort_rebind(base, cfg, target, local, op)
        _check_runtime_residue(base)
        verify_static(base)
        if not op:
            require(evaluate_library_mode(base, cfg) == "v2_active"
                    and not has_blocking_transactions(base, cfg).has_blocking
                    and not entries(target), "rebind_blocked")
            op = {"operation_id": secrets.token_hex(10), "library_id": library,
                  "from": str(old), "to": str(new), "phase": "intent_recorded"}
            local = dict(local, rebind_intent=op)
            fs.durable_write_yaml(base / LOCAL, local)  # R1
        header = dict(schema_version=2, library_id=library, bound_base_dir=canonical(base))
        reservation = {**header, "state": "rebinding_target", "operation_id": op["operation_id"],
                       "from": str(old)}
        active = dict(header, state="active", last_rebind_operation_id=op["operation_id"])
        require(all(p.name == EXTERNAL for p in entries(target)), "target_not_empty")
        if op["phase"] == "intent_recorded":
            require(not has_blocking_transactions(
                base, cfg, exclude_rebind_op_id=op["operation_id"]).has_blocking, "rebind_blocked")
            if not present(target / EXTERNAL):
                fs.durable_write_yaml(target / EXTERNAL, reservation, no_overwrite=True)  # R2
            require(external_binding(target) == reservation, "reservation_mismatch")
            local = dict(local, bound_transaction_dir=str(new),
                         rebind_intent=dict(op, phase="local_switched"))
            fs.durable_write_yaml(base / LOCAL, local)  # R3
        if external_binding(target) == reservation:
            require(_active_owner(base, source, library)
                    and all(p.name == EXTERNAL for p in entries(source)), "lost_source")
            fs.durable_write_yaml(target / EXTERNAL, active)  # R4
        require(local_binding(base) == local and external_binding(target) == active,
                "switch_unconfirmed")
        if present(source / EXTERNAL) and external_binding(source)["library_id"] == library:
            require(_active_owner(base, source, library)
                    and all(p.name == EXTERNAL for p in entries(source)), "source_not_clear")
            fs.durable_unlink(source / EXTERNAL)  # R5
        _clear_rebind(base, local)  # R6. Source may already have been legitimately reused.
