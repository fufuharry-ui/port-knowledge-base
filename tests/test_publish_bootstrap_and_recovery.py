"""Inject crashes at the durable filesystem boundary, not in a test-only state machine."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from api import durable_fs as fs
from api.publish_binding import INTENT, LOCAL, EXTERNAL, PublishError, evaluate_library_mode, read
from api.publish_store import PUB, RECEIPTS, verify_static
from api.runtime_guard import load_compile_runtime_config, library_locks
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import legacy, put


class Crash(BaseException):
    pass


def engine():
    from importlib.util import find_spec
    assert find_spec("api.publish_transactions"), "missing v2 bootstrap and recovery"
    from api import publish_transactions
    return publish_transactions


def start(base):
    return engine().bootstrap(base, seed_ontology=base / "seed.yaml")


def resume(base):
    cfg = load_compile_runtime_config(base)
    with library_locks(base, cfg.transaction_dir):
        return engine().recover_library(base, cfg)


def setup_library(base):
    legacy(base)
    put(base / "seed.yaml", {"ontology_tree": [{"term": "root"}]})
    return load_compile_runtime_config(base)


def crash_after(mp, point, error=Crash):
    def interrupt(stage):
        if stage == point:
            raise error(stage)

    def wrap(name, callback):
        original = getattr(fs, name)

        def wrapped(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            callback(Path(path), *args, **kwargs)
            return result
        mp.setattr(fs, name, wrapped)

    def wrote(path, data, **kw):
        if path.name == "manifest.yaml":
            interrupt("flags" if data["cleanup_verified"] else data["state"])
        elif path.name == Path(INTENT).name:
            interrupt("intent-" + data["phase"])
        elif path.name in ("binding.yaml", EXTERNAL):
            interrupt(path.name + "-" + data["state"])
        elif path.parent.name == "terminal":
            interrupt("receipt")
        elif path.name == ".owner.yaml":
            interrupt("owner")

    def created(path, **kw):
        if path.name.startswith(".building-"):
            if point == "owner_tmp":
                (path / ".owner.yaml.x.tmp").write_bytes(b"[")
                raise Crash(point)
            interrupt("mkdir")
        if path.name == "published":
            interrupt("empty_published")

    def written_bytes(path, *args, **kw):
        if path.name.startswith("bootstrap-seed-"):
            interrupt("seed")
        if path.parent.name == "seeds":
            interrupt("seed_published")
        interrupt(path.name)

    def removed(path):
        if path.name.startswith("bootstrap-seed-"):
            interrupt("seed_deleted")
        interrupt("delete-" + path.name)

    def moved(path, target):
        if path.name.startswith(".staging-v2-"):
            interrupt("prepared_dir")
        elif path.name.startswith(".building-"):
            interrupt("object")
        elif target.name.startswith(".cleanup-v2-"):
            interrupt("quarantine")

    wrap("durable_write_yaml", wrote)
    wrap("durable_makedirs", created)
    wrap("durable_write_bytes", written_bytes)
    wrap("durable_unlink", removed)
    wrap("durable_publish_directory", moved)


BEFORE = ["seed", "intent-intent_recorded", EXTERNAL+"-initializing", "intent-external_bound",
          "empty_published", "binding.yaml-initializing", "intent-local_bound", "PREPARED",
          "prepared_dir", "intent-prepared", "mkdir", "owner_tmp", "owner", "object",
          "seed_published"]
AFTER = ["COMMITTED", "id_allocations.jsonl", "id_registry.yaml", "current.yaml",
         "applied_history.yaml", EXTERNAL+"-active", "binding.yaml-active", "receipt",
         "flags", "quarantine", "seed_deleted"]


@pytest.mark.parametrize("stage", BEFORE + AFTER)
def test_recover_all_windows_then_repeat(tmp_path, stage, monkeypatch):
    cfg = setup_library(tmp_path)
    before = snapshot(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, stage)
        with pytest.raises(Crash, match=stage):
            start(tmp_path)
    if stage == "seed":
        assert evaluate_library_mode(tmp_path, cfg) == "v2_initializing_orphan_seed"
    mode = "v1" if stage in BEFORE else "v2_active"
    assert resume(tmp_path) == mode
    assert resume(tmp_path) == mode
    assert evaluate_library_mode(tmp_path, cfg) == mode
    assert not (tmp_path / INTENT).exists()
    assert not list((tmp_path / ".runtime").glob("bootstrap-seed-*"))
    if mode == "v1":
        assert not (tmp_path / PUB).exists()
        assert not (tmp_path / RECEIPTS).exists()
    else:
        assert verify_static(tmp_path)["generation_id"] == "G1"
        assert [p.name for p in cfg.transaction_dir.iterdir()] == [EXTERNAL]
    assert all((tmp_path / p).read_bytes() == b for p, b in before.items() if b is not None)


@pytest.mark.parametrize("point", ["intent-aborting", "delete-binding.yaml",
                                   "delete-library-binding.yaml", "seed_deleted"])
def test_repeated_crash_during_abort(tmp_path, monkeypatch, point):
    setup_library(tmp_path)
    for stage, action in (("seed_published", start), (point, resume)):
        with monkeypatch.context() as mp:
            crash_after(mp, stage)
            with pytest.raises(Crash, match=stage):
                action(tmp_path)
    assert read(tmp_path / INTENT)["phase"] == "aborting"
    assert resume(tmp_path) == "v1"
    assert not (tmp_path / PUB).exists()


def test_commit_exception_after_replace_goes_forward_immediately(tmp_path, monkeypatch):
    setup_library(tmp_path)
    crash_after(monkeypatch, "COMMITTED", OSError)
    start(tmp_path)
    assert verify_static(tmp_path)["kind"] == "bootstrap"
    assert not (tmp_path / INTENT).exists()


@pytest.mark.parametrize("kind", ["only_tmp", "both", "corrupt", "different", "unknown"])
def test_terminal_exclusive_crash_windows(tmp_path, kind, monkeypatch):
    setup_library(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "receipt")
        with pytest.raises(Crash):
            start(tmp_path)
    receipt, = (tmp_path / RECEIPTS / "terminal").iterdir()
    temp = receipt.with_name(("unknown" if kind == "unknown" else receipt.name) + ".x.tmp")
    temp.write_bytes(b"allocated_ids: [")  # An incomplete YAML document, not a scalar.
    old, inode = receipt.read_bytes(), receipt.stat().st_ino
    if kind == "only_tmp":
        receipt.unlink()
    if kind == "corrupt":
        receipt.write_bytes(b"[")
    if kind == "different":
        put(receipt, {**read(receipt), "kind": "delete"})
    if kind in ("corrupt", "different", "unknown"):
        before = snapshot(tmp_path)
        with pytest.raises(PublishError):
            resume(tmp_path)
        assert snapshot(tmp_path) == before
    else:
        assert resume(tmp_path) == "v2_active"
        assert receipt.read_bytes() == old and not temp.exists()
        if kind == "both":
            assert receipt.stat().st_ino == inode


@pytest.mark.parametrize("damage", ["drift", "seed_missing", "seed_changed", "owner"])
def test_preserve_unknown_provenance(tmp_path, damage, monkeypatch):
    setup_library(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "object")
        with pytest.raises(Crash):
            start(tmp_path)
    seed = tmp_path / read(tmp_path / INTENT)["seed_snapshot_relpath"]
    if damage == "drift":
        monkeypatch.setenv("COMPILE_TRANSACTION_DIR", "elsewhere")
    elif damage == "seed_missing":
        seed.unlink()
    elif damage == "seed_changed":
        seed.write_bytes(b"other")
    else:
        (tmp_path / PUB / "versions/a/V1/.owner.yaml").unlink()
    if damage == "drift":
        # The protocol may establish its deterministic lock root before rejecting drift.
        (tmp_path / ".port-kb-txn-locks").mkdir()
    before = snapshot(tmp_path)
    with pytest.raises(PublishError, match="bootstrap_config_drift" if damage == "drift" else "."):
        resume(tmp_path)
    after = snapshot(tmp_path)
    assert {k:v for k,v in after.items() if k != str(Path(INTENT))} == {
        k:v for k,v in before.items() if k != str(Path(INTENT))}


@pytest.mark.parametrize("stage", ["object", "COMMITTED", "seed_deleted"])
def test_real_process_exit_restart(tmp_path, stage):
    engine()
    setup_library(tmp_path)
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_publish_bootstrap_and_recovery import start, crash_after, Crash, pytest
crash_after(pytest.MonkeyPatch(), sys.argv[2])
try:
    start(Path(sys.argv[1]))
except Crash:
    os._exit(73)
"""
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path), stage], timeout=40)
    assert result.returncode == 73
    assert resume(tmp_path) == ("v1" if stage == "object" else "v2_active")


@pytest.mark.parametrize("stage", ["intent-external_bound", "id_registry.yaml", "quarantine"])
def test_api_lifespan_replays_the_same_intent(tmp_path, stage, monkeypatch):
    from api.main import create_app
    from fastapi.testclient import TestClient
    from api.runtime_guard import TxnDirLock
    import portalocker
    cfg = setup_library(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, stage)
        with pytest.raises(Crash):
            start(tmp_path)
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        assert tc.get("/api/v1/ready").status_code == 200
        with pytest.raises(portalocker.exceptions.LockException):
            TxnDirLock(cfg.transaction_dir).acquire()
        if stage in AFTER:
            verify_static(tmp_path)
        else:
            assert not (tmp_path / PUB).exists()
    with TxnDirLock(cfg.transaction_dir):
        assert not (tmp_path / INTENT).exists()


def test_bootstrap_refuses_unidentified_upload_intake(tmp_path):
    cfg = setup_library(tmp_path)
    (cfg.upload_intake_dir / ".staging-unknown").mkdir(parents=True)
    with pytest.raises(PublishError):
        start(tmp_path)
    assert not (tmp_path / INTENT).exists() and not (tmp_path / PUB).exists()


def test_abort_does_not_remove_unowned_empty_directory(tmp_path, monkeypatch):
    setup_library(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "intent-external_bound")
        with pytest.raises(Crash):
            start(tmp_path)
    extra = tmp_path / PUB / "foreign"
    extra.mkdir(parents=True)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert extra.is_dir()


@pytest.mark.parametrize("conflict", [None, "generation_sha256", "state", "job_id", "scalar"])
def test_p6_receipt_checks_every_coexisting_tmp_before_cleanup(tmp_path, monkeypatch, conflict):
    setup_library(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "receipt")
        with pytest.raises(Crash):
            start(tmp_path)
    receipt, = (tmp_path / RECEIPTS / "terminal").iterdir()
    original = receipt.read_bytes()
    inode = receipt.stat().st_ino
    same = receipt.with_suffix(".yaml.a.tmp")
    same.write_bytes(original)
    torn = receipt.with_suffix(".yaml.b.tmp")
    torn.write_bytes(b"allocated_ids: [")
    if conflict:
        conflicting = receipt.with_suffix(".yaml.z.tmp")
        if conflict == "scalar":
            conflicting.write_bytes(b"torn")  # Valid YAML, but not the expected receipt.
        else:
            row = read(receipt)
            row[conflict] = {"generation_sha256": "0" * 64, "state": "ROLLED_BACK",
                             "job_id": "other"}[conflict]
            put(conflicting, row)
        before = snapshot(tmp_path)
        with pytest.raises(PublishError, match="^receipt_tmp_conflict$"):
            resume(tmp_path)
        assert snapshot(tmp_path) == before
    else:
        assert resume(tmp_path) == "v2_active"
        assert not same.exists() and not torn.exists()
    assert receipt.read_bytes() == original and receipt.stat().st_ino == inode
