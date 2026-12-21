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
