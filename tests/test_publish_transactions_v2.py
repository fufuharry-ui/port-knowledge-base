from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from api import durable_fs as fs
from api.publish_binding import PublishError, read
from api.publish_store import PUB, RECEIPTS, ledger_bytes, sha, watermark, verify_static
from test_publish_bootstrap_and_recovery import engine, resume, start, setup_library
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import put


def regular(base, state="PREPARED", allocated=False):
    tx = engine()
    cfg = setup_library(base)
    start(base)
    prev = (base / PUB / "id_allocations.jsonl").read_bytes()
    after = prev + ledger_bytes(["d"])
    folder = cfg.transaction_dir / "job"
    m = tx.ManifestV2(job_id="job", library_id=verify_static(base)["library_id"],
                      kind="upload", doc_id="d", state=state, owned_claims=[],
                      allocated_ids=["d"], prev_sha256=sha(prev),
                      ledger_watermark=watermark(after), allocation_committed=allocated)
    fs.durable_write_yaml(folder / "manifest.yaml", tx.asdict(m))
    return folder, m, after


@pytest.mark.parametrize("bad", [{"schema_version": True}, {"schema_version": 3},
                                 {"unexpected": 0}, {"state": "RUNNING"}, {"kind": "bad"},
                                 {"job_id": "x"}, {"process": {}}, {"allocated_ids": [".."]}])
def test_strict_manifest(tmp_path, bad):
    folder, m, _ = regular(tmp_path)
    put(folder / "manifest.yaml", {**engine().asdict(m), **bad})
    with pytest.raises(PublishError):
        engine().load_any_manifest(folder)


@pytest.mark.parametrize("state,committed,allowed", [
    ("PREPARED", False, True), ("PREPARED", True, False), ("SCHEDULED", False, False),
    ("SCHEDULED", True, False), ("ROLLBACKING", False, False),
])
def test_previous_digest_is_not_a_general_rollback_escape(tmp_path, state, committed, allowed):
    folder, m, _ = regular(tmp_path, state, committed)
    before = snapshot(tmp_path)
    if allowed:
        assert resume(tmp_path) == "v2_active"
        row = read(tmp_path / RECEIPTS / "terminal/job.yaml")
        assert row["state"] == "ROLLED_BACK" and row["allocated_ids"] == []
        verify_static(tmp_path)
    else:
        with pytest.raises(PublishError):
            resume(tmp_path)
        assert snapshot(tmp_path) == before


def test_rollback_keeps_permanent_ids_after_ledger_write(tmp_path):
    folder, _, after = regular(tmp_path)
    (tmp_path / PUB / "id_allocations.jsonl").write_bytes(after)
    assert resume(tmp_path) == "v2_active"
    assert (tmp_path / PUB / "id_allocations.jsonl").read_bytes() == after
    assert read(tmp_path / RECEIPTS / "terminal/job.yaml")["allocated_ids"] == ["d"]
    verify_static(tmp_path)


@pytest.mark.parametrize("matching", ["compile", "relate", "scan_error"])
def test_scheduled_orphan_must_block_without_killing(tmp_path, matching, monkeypatch):
    tx = engine()
    folder, m, payload = regular(tmp_path, "SCHEDULED", True)
    (tmp_path / PUB / "id_allocations.jsonl").write_bytes(payload)

    def processes():
        if matching == "scan_error":
            raise tx.psutil.Error()
        argv = ["py", "-m", "scripts.compile", "d"] if matching == "compile" else [
            "py", "/scripts/relate.py", "d"]
        return [SimpleNamespace(cmdline=lambda: argv, cwd=lambda: str(tmp_path / "raw/.."))]
    monkeypatch.setattr(tx.psutil, "process_iter", processes)
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert snapshot(tmp_path) == before


def test_kind_specific_transitions(tmp_path):
    tx = engine()
    folder, m, _ = regular(tmp_path)
    with pytest.raises(PublishError):
        tx.transition(folder, m, "COMMITTED")
    with pytest.raises(PublishError):
        tx.transition(folder, replace(m, kind="delete"), "SCHEDULED")
    assert tx.load_any_manifest(folder) == m


@pytest.mark.parametrize("case", ["mismatch", "survivor", "gone"])
def test_v2_recorded_tree_must_be_confirmed(tmp_path, monkeypatch, case):
    tx = engine()
    folder, m, payload = regular(tmp_path, "RUNNING", True)
    (tmp_path / PUB / "id_allocations.jsonl").write_bytes(payload)
    m = replace(m, process=dict(pid=42, create_time=1, platform="win32", process_group_id=42,
                                executable="python", command_fingerprint="scripts.compile|d",
                                cwd=str(tmp_path)))
    fs.durable_write_yaml(folder / "manifest.yaml", tx.asdict(m))
    status = "identity_mismatch" if case == "mismatch" else "process_gone"
    monkeypatch.setattr(tx.processes, "verify_process_identity",
                        lambda _: tx.processes.IdentityStatus(status))
    calls = []

    def sweep(identity, grace):
        calls.append(identity.pid)
        return (tx.processes.TerminationResult("survivors_remaining", (43,)) if case == "survivor"
                else tx.processes.TerminationResult("already_gone"))
    monkeypatch.setattr(tx.processes, "terminate_process_tree", sweep)
    before = snapshot(tmp_path)
    if case == "gone":
        assert resume(tmp_path) == "v2_active"
        assert not folder.exists()
    else:
        with pytest.raises(PublishError):
            resume(tmp_path)
        assert snapshot(tmp_path) == before
    assert calls == ([] if case == "mismatch" else [42])


def test_unallocated_rollback_mode_and_state_are_one_write(tmp_path, monkeypatch):
    from test_publish_bootstrap_and_recovery import Crash, crash_after
    folder, m, payload = regular(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "ROLLBACKING")
        with pytest.raises(Crash):
            resume(tmp_path)
    assert read(folder / "manifest.yaml")["rollback_mode"] == "unallocated_prepared"
    assert resume(tmp_path) == "v2_active"
    assert not folder.exists()


def test_permanent_receipt_required_even_when_manifest_says_cleanup_verified(tmp_path, monkeypatch):
    from test_publish_bootstrap_and_recovery import Crash, crash_after
    folder, _, _ = regular(tmp_path)
    with monkeypatch.context() as mp:
        crash_after(mp, "flags")
        with pytest.raises(Crash):
            resume(tmp_path)
    (tmp_path / RECEIPTS / "terminal/job.yaml").unlink()
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert folder.exists() and snapshot(tmp_path) == before


def test_acceptance_is_separate_and_not_high_water_evidence(tmp_path):
    tx = engine()
    _, m, _ = regular(tmp_path)
    tx.persist_acceptance(tmp_path, m)
    path = tmp_path / RECEIPTS / "accepted/job.yaml"
    assert read(path)["state"] == "ACCEPTED"
    before = path.read_bytes()
    verify_static(tmp_path)
    assert resume(tmp_path) == "v2_active"
    assert path.read_bytes() == before
    assert read(tmp_path / RECEIPTS / "terminal/job.yaml")["state"] == "ROLLED_BACK"


def test_existing_seed_never_replaced(tmp_path):
    tx = engine()
    seed = b"ontology_tree: []\n"
    root = tmp_path / PUB
    assert tx.publish_seed(root, seed) is False
    path = root / f"seeds/{sha(seed)}.yaml"
    inode = path.stat().st_ino
    assert tx.publish_seed(root, seed) is True
    assert path.stat().st_ino == inode
    path.write_bytes(b"damage")
    with pytest.raises(PublishError):
        tx.publish_seed(root, seed)
    assert path.read_bytes() == b"damage"


@pytest.mark.parametrize("command", [
    ["-m", "scripts.compile"], ["scripts/compile.py"],
    [r"C:\kb\scripts\compile.py"], ["-m", "scripts.relate"],
    ["scripts/relate.py"], [r"C:\kb\scripts\relate.py"],
])
@pytest.mark.parametrize("doc_id", [None, "doc_A"])
def test_p6_orphan_with_tail_flags(tmp_path, monkeypatch, command, doc_id):
    tx = engine()
    args = ["python", *command, "doc_A", "--force", "--tag", "batch"]
    proc = SimpleNamespace(cmdline=lambda: args, cwd=lambda: str(tmp_path / "raw/.."))
    monkeypatch.setattr(tx.psutil, "process_iter", lambda: [proc])
    tx.scan_orphans(tmp_path, "doc_A2")
    tx.scan_orphans(tmp_path / "another", doc_id)
    with pytest.raises(PublishError, match="orphan_compiler"):
        tx.scan_orphans(tmp_path, doc_id)
