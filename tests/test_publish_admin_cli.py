"""Offline operator commands and resumable rebind protocol."""
from pathlib import Path

import pytest

from api import durable_fs as fs
from api.publish_binding import EXTERNAL, LOCAL, canonical, read
from api.runtime_guard import TxnDirLock, load_compile_runtime_config
from test_publish_bootstrap_and_recovery import Crash, setup_library, start
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import put, legacy


def admin(*args):
    from importlib.util import find_spec
    assert find_spec("scripts.publish_admin"), "missing offline publish CLI"
    from scripts.publish_admin import main
    return main(list(map(str, args)))


def test_seed_selection_required_and_cli_report(tmp_path, capsys):
    legacy(tmp_path)
    with pytest.raises(SystemExit):
        admin("bootstrap", "--base-dir", tmp_path)
    assert not (tmp_path / ".runtime").exists()
    assert admin("bootstrap", "--base-dir", tmp_path, "--seed-mode", "empty") == 0
    assert "unreferenced_legacy_files" in capsys.readouterr().out
    before = snapshot(tmp_path)
    assert admin("bootstrap", "--base-dir", tmp_path, "--seed-mode", "empty") != 0
    assert snapshot(tmp_path) == before


def rebind_args(base, target):
    return ["rebind-txn-dir", "--base-dir", base, "--from",
            load_compile_runtime_config(base).transaction_dir, "--to", target]


def rebind_crash(base, monkeypatch, stage):
    setup_library(base)
    start(base)
    target = base / "new"
    args = rebind_args(base, target)
    source = args[4]
    original = fs.durable_write_yaml
    unlink = fs.durable_unlink

    def write(path, data, **kw):
        original(path, data, **kw)
        if path == target / EXTERNAL:
            step = 2 if data["state"] == "rebinding_target" else 4
        else:
            step = {"intent_recorded": 1, "local_switched": 3,
                    None: 6}[data.get("rebind_intent", {}).get("phase")]
        if step == stage:
            raise Crash()

    def remove(path):
        unlink(path)
        if path == source / EXTERNAL and stage == 5:
            raise Crash()
    with monkeypatch.context() as mp:
        mp.setattr(fs, "durable_write_yaml", write)
        mp.setattr(fs, "durable_unlink", remove)
        with pytest.raises(Crash):
            admin(*args)
    return args, source, target


@pytest.mark.parametrize("stage", [1, 2, 3, 4, 5, 6])
def test_resume_rebinding(tmp_path, stage, monkeypatch):
    args, source, target = rebind_crash(tmp_path, monkeypatch, stage)
    if stage == 5:
        put(source / EXTERNAL, dict(schema_version=2, state="active", library_id="third",
                                    bound_base_dir=canonical(tmp_path / "b")))
    before = snapshot(source)
    if stage != 6:
        assert admin(*args) == 0
    local, external = read(tmp_path / LOCAL), read(target / EXTERNAL)
    assert "rebind_intent" not in local
    assert local["bound_transaction_dir"] == canonical(target)
    assert local["library_id"] == external["library_id"]
    assert external["state"] == "active" and external["last_rebind_operation_id"]
    if stage == 5:
        assert snapshot(source) == before
    else:
        assert not (source / EXTERNAL).exists()


@pytest.mark.parametrize("case,success", [
    ("busy_v1", True), ("tmp", True), ("foreign", True), ("invalid", False),
    ("missing", False), ("bad_schema", False), ("own_other_operation", False),
    ("reserved", False), ("old_blocker", False),
])
def test_abort_rebind_only_pre_reservation(tmp_path, monkeypatch, case, success):
    args, source, target = rebind_crash(tmp_path, monkeypatch, 2 if case == "reserved" else 1)
    target.mkdir(exist_ok=True)
    if case == "tmp":
        (target / (EXTERNAL + ".s.tmp")).write_bytes(b"[")
    elif case == "old_blocker":
        (source / "unrecognized").touch()
    elif case == "invalid":
        (target / EXTERNAL).write_bytes(b"[")
    elif case not in ("reserved", "busy_v1"):
        data = dict(schema_version=2, library_id="foreign", state="active",
                    bound_base_dir=canonical(tmp_path / "B"))
        if case == "missing":
            del data["bound_base_dir"]
        if case == "bad_schema":
            data["schema_version"] = True
        if case == "own_other_operation":
            data.update(library_id=read(tmp_path / LOCAL)["library_id"],
                        bound_base_dir=canonical(tmp_path))
        put(target / EXTERNAL, data)
    if case == "busy_v1":
        (target / ".staging-b").mkdir()
    before = snapshot(target)
    with TxnDirLock(target):
        assert (admin(*args, "--abort") == 0) == success
    assert snapshot(target) == before
    assert ("rebind_intent" not in read(tmp_path / LOCAL)) == success
    if case == "reserved":
        assert admin(*args) == 0


@pytest.mark.parametrize("target", ["raw", "meta", ".runtime", ".runtime/compile-transactions",
                                    ".runtime/compile-transactions/child", ".runtime/bootstrap-seed-x"])
def test_rebind_path_rejected_before_locks(tmp_path, target):
    assert admin(*rebind_args(tmp_path, tmp_path / target)) != 0
    assert not list(tmp_path.iterdir())
