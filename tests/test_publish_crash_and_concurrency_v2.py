from contextlib import contextmanager

import pytest
from api import publish_transactions as tx, publish_store as store
from api.publish_binding import PublishError, read
from test_publish_bootstrap_and_recovery import setup_library, start, resume, Crash
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import put


@pytest.mark.parametrize("stage", ["intent", "tmp", "both", "renamed", "empty"])
def test_staging_recovery(tmp_path, stage):
    cfg = setup_library(tmp_path)
    start(tmp_path)
    m = tx.prepare_manifest(tmp_path, "delete", "a")
    tx.write_staging_intent(tmp_path, m)
    folder = cfg.transaction_dir / (".staging-v2-" + m.job_id)
    if stage != "intent":
        folder.mkdir()
    if stage in {"tmp", "both"}:
        put(folder / "manifest.yaml.x.tmp", tx.serialize_v2_manifest(m))
    if stage in {"both", "renamed"}:
        put(folder / "manifest.yaml", tx.serialize_v2_manifest(m))
    if stage == "renamed":
        folder.rename(folder.with_name(m.job_id))
    assert resume(tmp_path) == resume(tmp_path) == "v2_active"
    assert store.verify_static(tmp_path)["generation_id"] == "G1"
    assert not folder.exists()


def prepared(base, kind="upload", doc="new"):
    cfg = setup_library(base)
    start(base)
    m = tx.prepare_manifest(base, kind, doc)
    folder = tx.stage_transaction(base, cfg, m)
    return cfg, m, folder, base / store.PUB


def put_point(root, m, point):
    ledger = root / "id_allocations.jsonl"
    if point[0] == "1":
        ledger.write_bytes(ledger.read_bytes() + store.ledger_bytes(m.allocated_ids))
    if point[1] == "1":
        put(root / "id_registry.yaml", {"ids":["a","b","c",m.doc_id]})
    if point[2] == "1":
        (root / store.RESERVATIONS).write_bytes(store.reservation_line(tx._row(m)))


@pytest.mark.parametrize("point", ["000", "100", "110", "111", "001", "101", "010", "011"])
def test_all_physical_prefixes_and_reentry(tmp_path, point, monkeypatch):
    cfg, m, folder, root = prepared(tmp_path)
    put_point(root, m, point)
    before = snapshot(tmp_path)
    if point not in ("000", "100", "110", "111"):
        with pytest.raises(PublishError):
            resume(tmp_path)
        assert snapshot(tmp_path) == before
        return
    original = tx.fs.durable_write_yaml

    def crash(p, data, **kw):
        original(p, data, **kw)
        if p.name == "manifest.yaml" and data["state"] == "ROLLED_BACK":
            raise Crash()

    with monkeypatch.context() as mp:
        mp.setattr(tx.fs, "durable_write_yaml", crash)
        with pytest.raises(Crash):
            resume(tmp_path)
    cur, active, busy = tx.verify_online_active(tmp_path, cfg)
    assert busy and active.state == "ROLLED_BACK" and cur["generation_id"] == "G1"
    if point == "110":
        path = folder / "manifest.yaml"
        data = read(path)
        put(path, dict(data, prev_sha256="0"*64))
        with pytest.raises(PublishError):
            resume(tmp_path)
        put(path, data)
    assert resume(tmp_path) == "v2_active"
    row = read(tmp_path / store.RECEIPTS / "terminal" / (m.job_id + ".yaml"))
    assert row["allocated_ids"] == ([] if point == "000" else ["new"])
    assert row["reserved_generation_id"] == ("G2" if point == "111" else None)
    if point == "000":
        assert not (root / store.RESERVATIONS).exists()
    store.verify_static(tmp_path)


def test_flags_downgrade_and_unknown_tail_are_never_repaired(tmp_path, monkeypatch):
    cfg, m, folder, root = prepared(tmp_path)
    put_point(root, m, "111")
    path = folder / "manifest.yaml"
    calls = []
    monkeypatch.setattr(tx, "_stop_recorded", lambda *a: calls.append(a))
    for a, r in ((True,False), (False,True), (True,True)):
        put(path, dict(tx.asdict(m), allocation_committed=a, reservation_committed=r))
        with pytest.raises(PublishError):
            resume(tmp_path)
    data = {k:v for k,v in tx.asdict(m).items() if k in tx.LEGACY}
    put(path, dict(data, owned_claims=[]))
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert not calls and snapshot(tmp_path) == before
    put(path, tx.asdict(m))
    assert tx.verify_online_active(tmp_path,cfg)[0]["generation_id"] == "G1"
    with (root / store.RESERVATIONS).open("ab") as f:
        f.write(b"{}\n")
    with pytest.raises(PublishError):
        tx.verify_online_active(tmp_path,cfg)


def test_permanent_rollback_reservations_and_wrong_watermark(tmp_path):
    cfg, m, folder, root = prepared(tmp_path, "recompile", "a")
    for expected in range(2, 11):
        if expected > 2:
            m = tx.prepare_manifest(tmp_path, "recompile", "a")
            folder = tx.stage_transaction(tmp_path, cfg, m)
        assert m.reserved_generation_id == f"G{expected}" and m.reserved_compile_id == f"C{expected}"
        with tx.PUBLISH_STATE_LOCK:
            tx.allocate(tmp_path, folder, m)
        assert resume(tmp_path) == "v2_active"
        if expected == 2:
            first = tmp_path / store.RECEIPTS / "terminal" / (m.job_id + ".yaml")
    original = read(first)
    path = root / store.RESERVATIONS
    put(first, dict(original, reservation_watermark=store.watermark(path.read_bytes())))
    with pytest.raises(PublishError, match="reservation_tail"):
        store.verify_static(tmp_path)
    put(first, original)
    path.unlink()
    with pytest.raises(PublishError, match="reservation_ledger_missing"):
        store.verify_static(tmp_path)


@pytest.mark.parametrize("category", ["accepted", "terminal"])
def test_tmp_conflict_even_without_formal_receipt(tmp_path, category):
    cfg, m, folder, root = prepared(tmp_path)
    p = tmp_path / store.RECEIPTS / category / (m.job_id + ".yaml.x.tmp")
    put(p, {"job_id":"wrong"})
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert snapshot(tmp_path) == before
    p.write_bytes(b"job_id: [")
    assert resume(tmp_path) == "v2_active" and not p.exists()


def test_job_bound_intent_and_probe(tmp_path):
    from api import publish_binding as b
    from scripts.compile_recovery import main
    cfg = setup_library(tmp_path)
    start(tmp_path)
    m = tx.prepare_manifest(tmp_path, "delete", "b")
    tx.write_staging_intent(tmp_path,m)
    assert b.has_blocking_transactions(tmp_path,cfg).has_blocking
    assert main(["recover", "other", "--base-dir", str(tmp_path)]) == 1
    assert (tmp_path / b.STAGING_INTENT).exists()
    assert main(["recover", m.job_id, "--base-dir", str(tmp_path)]) == 0
    probe = cfg.transaction_dir / ".durable-probe.ab.tmp"
    probe.write_bytes(b"foreign")
    with pytest.raises(PublishError):
        resume(tmp_path)
    probe.write_bytes(b"e005-durable-")
    assert b.has_blocking_transactions(tmp_path,cfg).has_blocking
    assert resume(tmp_path) == "v2_active" and not probe.exists()


def test_commit_exception_and_intermediate_views(tmp_path, monkeypatch):
    from api import publish_engine as engine
    from api.publish_reader import PublishedSnapshotReader
    cfg = setup_library(tmp_path)
    start(tmp_path)
    snap = PublishedSnapshotReader(tmp_path).load()
    m = tx.prepare_manifest(tmp_path,"delete","b")
    folder = tx.stage_transaction(tmp_path,cfg,m)
    m = tx.allocate(tmp_path,folder,m)
    changes = engine.build_generation(snap,folder,m)
    original = tx.fs.durable_write_yaml
    states = []

    def interrupt(p, data, **kw):
        original(p, data, **kw)
        if data.get("state") == "COMMITTED" and not data.get("cleanup_verified"):
            states.append(engine.job_status(tmp_path,cfg,m.job_id)["state"])
            if p.name == "manifest.yaml":
                raise OSError("post replace")
    monkeypatch.setattr(tx.fs, "durable_write_yaml", interrupt)
    engine._commit(tmp_path,cfg,folder,m,changes)
    assert states == ["RUNNING", "RUNNING", "COMMITTED"]
    assert store.verify_static(tmp_path)["generation_id"] == "G2"


@pytest.mark.parametrize("phase", ["object_cleanup", "quarantine_cleanup"])
def test_unlocked_cleanup_concurrent_read_and_write(tmp_path, phase, monkeypatch):
    from api import publish_engine as engine, publish_binding as binding
    from api.main import create_app
    from fastapi.testclient import TestClient
    from concurrent.futures import ThreadPoolExecutor
    import threading
    cfg = setup_library(tmp_path)
    start(tmp_path)
    waiting, release = threading.Event(), threading.Event()
    original = tx._safe_remove
    build = engine.build_generation

    def pause(path):
        if read(tmp_path / binding.CLEANUP_INTENT)["phase"] == phase:
            waiting.set()
            assert release.wait(60)
        original(path)

    def fail(*args):
        build(*args)
        raise OSError("precommit")

    monkeypatch.setattr(tx, "_safe_remove", pause)
    if phase == "object_cleanup":
        monkeypatch.setattr(engine, "build_generation", fail)
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc, ThreadPoolExecutor(1) as pool:
        task = pool.submit(tc.delete, "/api/v1/docs/a")
        try:
            assert waiting.wait(60)
            info = read(tmp_path / binding.CLEANUP_INTENT)
            assert tc.get("/api/v1/docs").status_code == 200
            assert tc.get("/api/v1/jobs/" + info["job_id"]).status_code == 200
            assert tc.delete("/api/v1/docs/b").status_code == 409
            assert tc.get("/api/v1/ready").status_code == 200
            assert binding.has_blocking_transactions(tmp_path,cfg).has_blocking
        finally:
            release.set()
        assert task.result().status_code == (503 if phase == "object_cleanup" else 200)
        assert tc.get("/api/v1/ready").status_code == 200


@pytest.mark.parametrize("point", ["COMMITTED","current.yaml","applied_history.yaml","quarantine","object"])
def test_real_process_exit_and_second_restart(tmp_path,point):
    import subprocess
    import sys
    setup_library(tmp_path)
    start(tmp_path)
    code = """
from pathlib import Path
import sys, os
from api import publish_transactions as t, publish_engine as e, publish_binding as b
from api.publish_reader import PublishedSnapshotReader
from api.runtime_guard import library_locks, load_compile_runtime_config
base, point = Path(sys.argv[1]), sys.argv[2]
cfg = load_compile_runtime_config(base)
with library_locks(base,cfg.transaction_dir):
    snap = PublishedSnapshotReader(base).load()
    m = t.prepare_manifest(base, 'delete', 'a')
    folder = t.stage_transaction(base,cfg,m)
    m = t.allocate(base,folder,m)
    changes = e.build_generation(snap, folder, m)
    orig, remove = t.fs.durable_write_bytes, t.shutil.rmtree
    def crash(path, data, **kw):
        orig(path,data,**kw)
        if path.name == point or (point=='COMMITTED' and path.name=='manifest.yaml'):
            os._exit(71)
    def partial(path):
        if point=='object':
            (path/'.owner.yaml').unlink()
        else:
            remove(path)
        os._exit(71)
    t.fs.durable_write_bytes = crash
    if point in ('object','quarantine'):
        t.shutil.rmtree = partial
    if point=='object':
        with t.PUBLISH_STATE_LOCK:
            t._rollback(base,cfg,folder,m)
    else:
        e._commit(base,cfg,folder,m,changes)
"""
    assert subprocess.run([sys.executable, "-c", code, str(tmp_path),point],timeout=90).returncode == 71
    assert resume(tmp_path) == resume(tmp_path) == "v2_active"
    assert store.verify_static(tmp_path)["generation_id"] == ("G1" if point=="object" else "G2")


@pytest.mark.parametrize("failed_exit", [False, True])
def test_denied_identity_closes_kills_waits_before_rollback(tmp_path, monkeypatch, failed_exit):
    from api import publish_engine as engine
    from types import SimpleNamespace as NS
    from unittest.mock import Mock
    cfg, m, folder, root = prepared(tmp_path, "recompile", "a")
    worker = Mock(pid=9876)
    worker.stdin.closed = False
    worker.poll.return_value = None if failed_exit else 1
    monkeypatch.setattr(engine.subprocess, "Popen", Mock(return_value=worker))
    monkeypatch.setattr(engine, "_identity", Mock(side_effect=tx.psutil.AccessDenied(9876)))
    scan = Mock()
    monkeypatch.setattr(tx, "_scan_strict_v2_survivors", scan)
    with pytest.raises(engine.ProcessUnconfirmed if failed_exit else tx.psutil.AccessDenied) as err:
        engine.spawn_v2_compile_process(tmp_path, cfg, m)
    worker.stdin.close.assert_called_once()
    worker.stdin.write.assert_not_called()
    worker.kill.assert_called_once()
    worker.wait.assert_called_once()
    assert scan.call_count == int(not failed_exit)
    if failed_exit:
        readiness = Mock()
        engine._fail(NS(config=cfg,readiness=readiness), tmp_path, folder, err.value)
        readiness.mark_recovery_required.assert_called_once()
        assert folder.exists()


@pytest.mark.parametrize("case", ["match","uncertain","gone","wrong_cwd"])
def test_no_signals_for_gone_root_or_unproven_tree(tmp_path, monkeypatch, case):
    from unittest.mock import Mock
    from types import SimpleNamespace as NS
    identity = dict(pid=999999, create_time=1.0, executable="python", cwd=str(tmp_path),
                    command_fingerprint="scripts.compile|a", process_group_id=999999, platform="windows")
    if case == "wrong_cwd":
        identity["cwd"] = str(tmp_path / "wrong")
    m = NS(doc_id="a", process=identity)
    proc = Mock()
    proc.cmdline.return_value = ["python","-m","scripts.compile","a"]
    proc.cwd.return_value = str(tmp_path)
    if case == "uncertain":
        proc.cmdline.side_effect = tx.psutil.AccessDenied(101)
        proc.name.return_value = "python.exe"
    monkeypatch.setattr(tx.psutil, "Process", Mock(side_effect=tx.psutil.NoSuchProcess(999999)))
    monkeypatch.setattr(tx.psutil, "process_iter", lambda: [] if case=="gone" else [proc])
    kill = Mock()
    monkeypatch.setattr(tx.processes, "terminate_process_tree", kill)
    if case == "gone":
        tx.stop_v2_recorded_process(tmp_path,None,m)
    else:
        with pytest.raises(PublishError):
            tx.stop_v2_recorded_process(tmp_path,None,m)
    kill.assert_not_called()
    proc.kill.assert_not_called()
    proc.terminate.assert_not_called()


def test_committed_corrupt_registry_is_read_only(tmp_path):
    from api import publish_engine as engine
    from api.publish_reader import PublishedSnapshotReader
    cfg = setup_library(tmp_path)
    start(tmp_path)
    snap = PublishedSnapshotReader(tmp_path).load()
    m = tx.prepare_manifest(tmp_path,"delete","b")
    folder = tx.stage_transaction(tmp_path,cfg,m)
    m = tx.allocate(tmp_path,folder,m)
    changes = engine.build_generation(snap,folder,m)
    tx.transition(folder,m,"COMMITTED",**changes)
    put(tmp_path / store.PUB / "id_registry.yaml", {"ids":["a","b"]})
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("phase", ["object_cleanup", "quarantine_cleanup"])
def test_conflicting_cleanup_intent_or_foreign_quarantine(tmp_path, phase, monkeypatch):
    from api import publish_engine as engine, publish_binding as b
    from api.publish_reader import PublishedSnapshotReader
    cfg = setup_library(tmp_path)
    start(tmp_path)
    snap = PublishedSnapshotReader(tmp_path).load()
    m = tx.prepare_manifest(tmp_path,"delete","b")
    folder = tx.stage_transaction(tmp_path,cfg,m)
    m = tx.allocate(tmp_path,folder,m)
    changes = engine.build_generation(snap,folder,m)

    def crash(path):
        raise Crash()
    with monkeypatch.context() as mp:
        mp.setattr(tx, "_safe_remove", crash)
        with pytest.raises(Crash), tx.PUBLISH_STATE_LOCK:
            if phase == "object_cleanup":
                tx._rollback(tmp_path,cfg,folder,m)
            else:
                engine._commit(tmp_path,cfg,folder,m,changes)
    intent = read(tmp_path / b.CLEANUP_INTENT)
    assert intent["phase"] == phase
    if phase == "object_cleanup":
        intent["targets"][0]["path"] = "generations/G9"
        put(tmp_path / store.PUB / "generations/G9/unrelated", {"other":True})
        put(tmp_path / b.CLEANUP_INTENT, intent)
    else:
        path = cfg.transaction_dir / intent["name"] / "manifest.yaml"
        put(path, dict(read(path),library_id="foreign"))
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert snapshot(tmp_path) == before


def test_superseded_commit_never_rewinds_or_reappends(tmp_path):
    from api import publish_engine as engine
    from api.publish_reader import PublishedSnapshotReader
    cfg = setup_library(tmp_path)
    start(tmp_path)
    first = None
    for doc in "ab":
        snap = PublishedSnapshotReader(tmp_path).load()
        m = tx.prepare_manifest(tmp_path,"delete",doc)
        folder = tx.stage_transaction(tmp_path,cfg,m)
        m = tx.allocate(tmp_path,folder,m)
        changes = engine.build_generation(snap,folder,m)
        engine._commit(tmp_path,cfg,folder,m,changes)
        if first is None:
            first = tx.replace(m, state="COMMITTED", **changes)
    before = snapshot(tmp_path)
    tx._forward_commit(tmp_path, first)
    assert snapshot(tmp_path) == before and store.verify_static(tmp_path)["generation_id"] == "G3"


def test_online_scheduled_unknown_tail_and_orphan_acceptance(tmp_path):
    from fastapi.testclient import TestClient
    from api.main import create_app
    cfg = setup_library(tmp_path)
    start(tmp_path)
    app = create_app(base_dir=tmp_path, allow_path_override=True)
    with TestClient(app) as tc:
        m = tx.prepare_manifest(tmp_path,"recompile","a")
        folder = tx.stage_transaction(tmp_path,cfg,m)
        tx.persist_acceptance(tmp_path,m)
        m = tx.allocate(tmp_path,folder,m)
        assert tc.get("/api/v1/jobs/" + m.job_id).json()["state"] == "SCHEDULED"
        assert tc.get("/api/v1/docs/a").json()["compile_id"] == "C1"
        assert tc.delete("/api/v1/docs/b").status_code == 409
        assert tc.get("/api/v1/ready").status_code == 200
        p = tmp_path / store.PUB / store.RESERVATIONS
        data = p.read_bytes()
        p.write_bytes(data+b"{}\n")
        before = snapshot(tmp_path)
        assert tc.get("/api/v1/docs/a").status_code == 503
        assert snapshot(tmp_path) == before
        p.write_bytes(data)
    assert resume(tmp_path) == "v2_active"
    with TestClient(app) as tc:
        path = tmp_path / store.RECEIPTS / "accepted" / (m.job_id + ".yaml")
        put(path.with_name("orphan.yaml"),dict(read(path),job_id="orphan"))
        assert tc.get("/api/v1/jobs/orphan").status_code == 503


def test_stage_rebind_and_external_identity_refused(tmp_path):
    from api import publish_binding as b
    cfg = setup_library(tmp_path)
    start(tmp_path)
    m = tx.prepare_manifest(tmp_path, "delete","a")
    tx.write_staging_intent(tmp_path,m)
    with pytest.raises(PublishError):
        b.rebind(tmp_path,cfg.transaction_dir,tmp_path / "new")
    intent = tmp_path / b.STAGING_INTENT
    put(intent,dict(read(intent),library_id="other"))
    before = snapshot(tmp_path)
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert snapshot(tmp_path)==before


def test_no_owner_no_cleanup_and_no_terminal(tmp_path):
    cfg,m,folder,root=prepared(tmp_path,"delete","a")
    m=tx.allocate(tmp_path,folder,m)
    extra=root / m.owned_claims[0]["target"]
    put(extra/"unclaimed",{})
    with pytest.raises(PublishError):
        resume(tmp_path)
    assert (extra/"unclaimed").exists()
    assert not (tmp_path / store.RECEIPTS / "terminal" / (m.job_id + ".yaml")).exists()


@contextmanager
def _test_compiler(base, *, children):
    """Only our synthetic worker and its children may receive test cleanup signals."""
    import os
    import subprocess
    import sys
    from api.publish_engine import _identity

    package = base / "scripts"
    package.mkdir(exist_ok=True)
    (package / "__init__.py").touch()
    (package / "compile.py").write_text("""
import os, signal, subprocess, sys, time
if os.name != "nt":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
children = []
if os.environ["WITH_CHILDREN"] == "1":
    for _ in range(2):
        children.append(subprocess.Popen([sys.executable, "-B", "-c",
            "import sys; sys.stdin.read(1)"], stdin=subprocess.PIPE))
print([p.pid for p in children], flush=True)
if children:
    sys.stdin.read(1)
    children[0].stdin.close()
time.sleep(90)
""", encoding="utf8")
    root = subprocess.Popen([sys.executable, "-B", "-m", "scripts.compile", "a"],
                            cwd=base, start_new_session=os.name != "nt",
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=dict(os.environ, WITH_CHILDREN=str(int(children))))
    captured = []
    try:
        import json
        pids = json.loads(root.stdout.readline())
        captured = tx.psutil.Process(root.pid).children()
        assert sorted(p.pid for p in captured) == sorted(pids)
        yield root, [next(p for p in captured if p.pid == pid) for pid in pids], tx.asdict(
            _identity(root.pid, base, "a"))
    finally:
        for child in captured:
            try:
                child.kill()
            except tx.psutil.NoSuchProcess:
                pass
        if root.poll() is None:
            root.kill()
        root.wait(10)
        root.stdin.close()
        root.stdout.close()


@pytest.mark.parametrize("race", ["none", "capture", "terminate"])
def test_p6a_live_tree_and_child_exit(tmp_path, race, monkeypatch):
    from types import SimpleNamespace
    cfg = setup_library(tmp_path)
    with _test_compiler(tmp_path, children=True) as (root, children, record):
        first, other = children
        method = "create_time" if race == "capture" else "terminate"
        original = getattr(tx.psutil.Process, method)
        seen = []

        def race_exit(proc, *args, **kwargs):
            if proc.pid == first.pid and not seen:
                seen.append(proc.pid)
                root.stdin.write(b"x")
                root.stdin.flush()
                first.wait(timeout=10)
                raise tx.psutil.NoSuchProcess(proc.pid)
            return original(proc, *args, **kwargs)

        # Inject the exit only on the captured handle, after psutil's enumeration.
        if race != "none":
            monkeypatch.setattr(tx.psutil.Process, "children", lambda p, recursive: children)
            monkeypatch.setattr(tx.psutil.Process, method, race_exit)
        m = SimpleNamespace(doc_id="a", process=record)
        tx.stop_v2_recorded_process(tmp_path, cfg, m)
        assert seen == ([] if race == "none" else [first.pid])
        assert root.poll() is not None and not other.is_running() and not first.is_running()


def test_p6a_gone_root_bystander_no_signals(tmp_path, monkeypatch):
    cfg, m, folder, _ = prepared(tmp_path, "recompile", "a")
    tx.persist_acceptance(tmp_path, m)
    m = tx.allocate(tmp_path, folder, m)
    with _test_compiler(tmp_path, children=False) as (root, _, record):
        m = tx.transition(folder, m, "RUNNING", process=record)
        root.terminate()
        root.wait(timeout=10)
    with _test_compiler(tmp_path, children=False) as (witness, _, identity):
        assert identity["command_fingerprint"] == record["command_fingerprint"]
        assert identity["cwd"] == record["cwd"] and witness.pid != record["pid"]
        before, signals = snapshot(tmp_path), []

        def forbidden(*args):
            signals.append(args)
            pytest.fail("unexpected signal")

        with monkeypatch.context() as mp:
            for method in ("terminate", "kill", "send_signal"):
                mp.setattr(tx.psutil.Process, method, forbidden)
            mp.setattr(tx.processes, "terminate_process_tree", forbidden)
            with pytest.raises(PublishError, match="orphan_compiler"):
                resume(tmp_path)
        assert not signals and witness.poll() is None
        assert snapshot(tmp_path) == before and tx.load_v2_manifest(folder) == m


@pytest.mark.parametrize("case", ["kill", "kill_race", "tolerance", "reused", "survivor"])
def test_p6a_verified_handles_only(tmp_path, monkeypatch, case):
    from types import SimpleNamespace as NS
    from unittest.mock import Mock
    record = dict(pid=101, create_time=1., executable="python", cwd=str(tmp_path),
                  command_fingerprint="scripts.compile|a", process_group_id=101, platform="windows")
    root, child = Mock(pid=101), Mock(pid=102)
    root.children.return_value = [child]
    root.create_time.return_value = 1.005 if case == "tolerance" else 1.
    child.create_time.side_effect = [2., 2.005 if case == "tolerance" else 2.,
                                     3. if case == "reused" else 2.]
    signals = []

    def kill_child():
        signals.append("child")
        if case == "kill_race":
            raise tx.psutil.NoSuchProcess(102)

    root.kill.side_effect = lambda: signals.append("root")
    child.kill.side_effect = kill_child
    wait = Mock(side_effect=[([], [root, child]), ([], [root] if case == "survivor" else [])])
    scan = Mock()
    monkeypatch.setattr(tx.psutil, "Process", {101:root, 102:child}.__getitem__)
    monkeypatch.setattr(tx.processes, "verify_process_identity", lambda _: NS(status="verified"))
    monkeypatch.setattr(tx.psutil, "wait_procs", wait)
    monkeypatch.setattr(tx, "_scan_strict_v2_survivors", scan)

    def stop():
        tx.stop_v2_recorded_process(tmp_path, NS(termination_grace_seconds=1), NS(doc_id="a", process=record))

    if case in ("reused", "survivor"):
        with pytest.raises(PublishError, match="identity_mismatch" if case == "reused" else "survivors_remaining"):
            stop()
        scan.assert_not_called()
        if case == "reused":
            assert not signals
            return
    else:
        stop()
        scan.assert_called_once_with(tmp_path, "a")
    assert signals == ["child", "root"]
    assert [c.args[0] for c in wait.call_args_list] == [[child, root], [root, child]]
    assert all(c.kwargs == {"timeout": 1} for c in wait.call_args_list)
