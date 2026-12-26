"""Offline, one-way migration and explicit rebinding. Never invoke v1 writers after bootstrap."""
import sys
sys.dont_write_bytecode = True

import argparse
import json
import os
from pathlib import Path, PureWindowsPath
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import durable_fs as fs, publish_store as store
from api.publish_binding import PublishError, rebind, require, validate_v2_transaction_dir
from api.runtime_guard import load_compile_runtime_config, overlaps, realpath_norm, redirected, txn_lock_path
from api.publish_transactions import bootstrap


def _identity(info):
    return info.st_dev, info.st_ino


def _parent_identity(path):
    for entry in (*reversed(path.parents), path):
        require(not redirected(entry) and entry.is_dir(), "unsafe_output")
    return _identity(path.lstat())


def _validate_seed_output_path(base, cfg, output):
    require(".." not in output.parts, "unsafe_output")
    target = output.absolute()
    parent_id = _parent_identity(target.parent)
    require(not redirected(target) and not target.exists() and target.name
            and not PureWindowsPath(target.name).is_reserved() and ":" not in target.name
            and target.name == target.name.rstrip(" ."), "unsafe_output")
    reserved = (base, cfg.transaction_dir, txn_lock_path(cfg.transaction_dir).parent,
                cfg.instance_lock_path, cfg.upload_intake_dir)
    for path in reserved:
        require(not overlaps(target, path.absolute())
                and not overlaps(realpath_norm(target), realpath_norm(path)), "unsafe_output")
    return target, parent_id


def _safe_unlink_owned_temp(temp, parent_id, file_id):
    if temp is None or file_id is None:
        return
    try:
        if (_parent_identity(temp.parent) == parent_id and not redirected(temp)
                and _identity(temp.lstat()) == file_id):
            temp.unlink()
    except (FileNotFoundError, PublishError):
        # A renamed directory or replaced file no longer belongs to this write.
        return


def _write_seed_to_existing_parent(base, cfg, target, parent_id, payload):
    temp = file_id = fd = None

    def recheck():
        require(_validate_seed_output_path(base, cfg, target) == (target, parent_id), "unsafe_output")
        if temp is not None:
            require(not redirected(temp) and _identity(temp.lstat()) == file_id
                    and temp.lstat().st_nlink == 1, "unsafe_output")

    try:
        recheck()
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=".seed-", suffix=".tmp")
        temp = Path(name)
        file_id = _identity(os.fstat(fd))
        with os.fdopen(fd, "wb") as stream:
            fd = None
            recheck()
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        recheck()
        # The link is the no-overwrite publication point. Never unlink the target,
        # including on a subsequent sync failure or if a different file appears.
        os.link(temp, target)
        require(_parent_identity(target.parent) == parent_id and not redirected(target)
                and _identity(target.lstat()) == file_id and target.read_bytes() == payload
                and _identity(target.lstat()) == file_id, "write_verify_failed")
        fs.fsync_parent_directory(target)
    finally:
        try:
            if fd is not None:
                os.close(fd)
        finally:
            _safe_unlink_owned_temp(temp, parent_id, file_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("bootstrap", allow_abbrev=False)
    bind = commands.add_parser("rebind-txn-dir", allow_abbrev=False)
    legacy = commands.add_parser("check-legacy", allow_abbrev=False)
    audit = commands.add_parser("check-v2-compat", allow_abbrev=False)
    seed = commands.add_parser("extract-legacy-seed", allow_abbrev=False)
    seed.add_argument("--output", required=True, type=Path)
    for cmd in (init, bind, legacy, audit, seed):
        cmd.add_argument("--base-dir", required=True, type=Path)
    group = init.add_mutually_exclusive_group(required=True)
    group.add_argument("--seed-ontology", type=Path)
    group.add_argument("--seed-mode", choices=["empty"])
    bind.add_argument("--from", dest="source", required=True, type=Path)
    bind.add_argument("--to", dest="target", required=True, type=Path)
    bind.add_argument("--abort", action="store_true")
    args = parser.parse_args(argv)
    try:
        base = args.base_dir.absolute()
        if args.command == "check-legacy":
            result = store.diagnose_legacy_ontology(base)
        elif args.command == "check-v2-compat":
            result = store.audit_v2_ontology_history(base)
        elif args.command == "extract-legacy-seed":
            store._check_legacy_redirects(base, full=True)
            store._check_legacy_metadata_identities(base)
            cfg = load_compile_runtime_config(base)
            validate_v2_transaction_dir(base, cfg.transaction_dir)
            target, parent_id = _validate_seed_output_path(base, cfg, args.output)
            payload, result = store.extract_legacy_seed(base, cfg=cfg)
            _write_seed_to_existing_parent(base, cfg, target, parent_id, payload)
        elif args.command == "bootstrap":
            result = bootstrap(base, seed_ontology=args.seed_ontology, seed_mode=args.seed_mode)
        else:
            rebind(base, args.source, args.target, abort=args.abort)
            result = dict(status="aborted" if args.abort else "rebound")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, PublishError) else "publish_admin_failed"
        print(json.dumps(dict(status="blocked", code=code)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
