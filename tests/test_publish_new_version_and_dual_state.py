"""P5. Only synthetic libraries and the offline provider are used here."""
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from api import publish_engine as engine, publish_store as store, publish_transactions as tx
from api.main import create_app
from api.publish_binding import PublishError, read
from api.publish_reader import PublishedSnapshotReader
from api.runtime_guard import load_compile_runtime_config
from test_publish_bootstrap_and_recovery import resume, setup_library, start
from test_publish_crash_and_concurrency_v2 import put_point, _test_compiler
from test_publish_engine_e2e import install_offline_compiler
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import legacy, put


API = "/api/v1/"
DTO = {"job_id", "kind", "doc_id", "state", "base_generation_id", "generation_id",
       "target_doc_version_id", "target_compile_id", "error_code"}


def client(base):
    return TestClient(create_app(base_dir=base, allow_path_override=True))


def post(tc, endpoint, data, name="new.txt"):
    return tc.post(API + endpoint, files={"file": (name, data)})


def version(tc, doc, data):
    result = post(tc, f"docs/{doc}/versions", data, "../new.txt")
    assert result.status_code == 200, result.text
    body = result.json()
    assert set(body) == {"status", "doc_id", "filename", "job_id", "base_generation_id",
                         "target_doc_version_id", "target_compile_id"}
    assert (body["status"], body["doc_id"], body["filename"]) == ("processing", doc, "new.txt")
    job = tc.get(API + "jobs/" + body["job_id"]).json()
    assert set(job) == DTO and job["state"] == "COMMITTED", job
    assert all(body[k] == job[k] for k in body.keys() & job.keys())
    return job


def rollback(base, kind, doc, point="A", accept=False):
    cfg = load_compile_runtime_config(base)
    m = tx.prepare_manifest(base, kind, doc)
    folder = tx.stage_transaction(base, cfg, m)
    if accept:
        tx.persist_acceptance(base, m)
    if point == "B":
        put_point(base / store.PUB, m, "110")
    if point == "C":
        tx.allocate(base, folder, m)
    assert resume(base) == "v2_active"
    return tx._receipt(base, m)


def test_sequences_causal_replay_and_identity(tmp_path):
    setup_library(tmp_path)
    start(tmp_path)
    b = rollback(tmp_path, "upload", "X", "B")
    a = rollback(tmp_path, "upload", "Y", accept=True)
    row = read(a)
    assert store.parsed_job_seq(row["job_id"]) == 2
    assert tx.prepare_manifest(tmp_path, "upload", "Y").reserved_compile_id == "C1"
    for change, code in [({"doc_id": "X"}, "doc_id_reused"),
                         ({"ledger_watermark": store.watermark(store.ledger_bytes(list("abc")))},
                          "allocation")]:
        put(a, dict(row, **change))
        with pytest.raises(PublishError, match=code):
            store.verify_static(tmp_path)
    put(a, {k: row[k] for k in store.ROW_KEYS_V2_LEGACY})
    with pytest.raises(PublishError, match="legacy_sequenced"):
        store.verify_static(tmp_path)
    put(a, row)
    accepted = a.parent.parent / "accepted" / a.name
    original = read(accepted)
    for kind in ("new_version", "bootstrap"):
        put(accepted, dict(original, kind=kind))
        for strict in (True, False):
            with pytest.raises(PublishError, match="acceptance_kind_mismatch|invalid_acceptance"):
                store.verify_static(tmp_path, strict_accepted=strict)
    put(accepted, original)
    for jid, kind, message in [
            ("j123_" + "a"*16, "upload", "invalid_sequenced"),
            ("j000000000000_" + "a"*16, "delete", "invalid_sequenced"),
            ("j000000000003_" + "A"*16, "delete", "invalid_sequenced"),
            ("j000000000001_" + "0"*16, "upload", "duplicate_sequence"),
            ("c"*32, "new_version", "new_version_requires")]:
        path = accepted.with_name(jid + ".yaml")
        put(path, dict(original, job_id=jid, kind=kind))
        with pytest.raises(PublishError, match=message):
            store.verify_static(tmp_path)
        path.unlink()
    old = "a"*32
    path = accepted.with_name(old + ".yaml")
    for kind in ("upload", "recompile", "delete"):
        put(path, dict(original, job_id=old, kind=kind))
        store.verify_static(tmp_path)
        with pytest.raises(PublishError, match="orphan"):
            store.verify_static(tmp_path, strict_accepted=True)
    path.unlink()
    with pytest.raises(PublishError, match="new_version_requires"):
        store.check_row(dict(row, job_id=old, kind="new_version"), row["library_id"],
                        (tmp_path / store.PUB / "id_allocations.jsonl").read_bytes())
    huge = "j999999999999_" + "e"*16
    put(a.with_name(huge + ".yaml"), dict(row, job_id=huge))
    before = snapshot(tmp_path)
    with pytest.raises(PublishError, match="sequence_exhausted"):
        tx.prepare_manifest(tmp_path, "new_version", "a")
    assert snapshot(tmp_path) == before and b.exists()


def test_compatibility_and_boundary_precedence():
    rows, data = [], b""
    for i in (1, 2):
        row = dict(job_id=f"J{i}", kind="recompile", doc_id="a", reserved_generation_id=f"G{i+1}",
                   reserved_doc_version_id="V1", reserved_compile_id=f"C{i+1}")
        data += store.reservation_line(row)
        rows.append(dict(row, reservation_watermark=store.watermark(data)))
    store.prove_reservations(data, rows, {"a": dict(doc_version_id="V1", compile_id="C1")})
    rows[0]["reservation_watermark"] = store.watermark(data)
    for payload, code in ((data, "reservation_tail"), (b"", "reservation_ledger_missing")):
        with pytest.raises(PublishError, match=code):
            store.prove_reservations(payload, rows, {})


def test_burned_version_recompile_and_causal_base(tmp_path, monkeypatch):
    install_offline_compiler(tmp_path, monkeypatch)
    setup_library(tmp_path)
    start(tmp_path)
    first = store.verify_static(tmp_path)
    burned = read(rollback(tmp_path, "new_version", "a", "C"))
    assert (burned["reserved_doc_version_id"], burned["reserved_compile_id"]) == ("V2", "C2")
    with client(tmp_path) as tc:
        result = tc.post(API + "docs/a/recompile").json()
        job = tc.get(API + "jobs/" + result["job_id"]).json()
        assert (job["state"], job["target_doc_version_id"], job["target_compile_id"]) == (
            "COMMITTED", "V1", "C3")
        updated = version(tc, "a", b"changed")
        assert (updated["target_doc_version_id"], updated["target_compile_id"]) == ("V3", "C4")
        history = tc.get(API + "docs/a/versions").json()
        assert [(v["doc_version_id"], v["compile_id"], v["first_generation_id"], v["is_current"])
                for v in history["versions"]] == [("V3", "C4", "G4", True), ("V1", "C3", "G1", False)]
        assert history["latest_job"] == updated and tc.get(API + "ready").status_code == 200
    path = rollback(tmp_path, "recompile", "a")
    row = read(path)
    put(path, dict(row, base_generation_id="G1", base_generation_sha256=first["generation_sha256"],
                   reservation_watermark=store.watermark(b"")))
    with pytest.raises(PublishError, match="wrong_base"):
        store.verify_static(tmp_path)
    put(path, dict(row, ledger_watermark=store.watermark(b"")))
    with pytest.raises(PublishError, match="allocation"):
        store.verify_static(tmp_path)


def test_timestamp_catalog_history_and_sparse_g1(tmp_path):
    legacy(tmp_path)
    for doc, timestamp in zip("abc", (123, "2026-10-01", None)):
        path = tmp_path / f"raw/{doc}.meta.yaml"
        put(path, dict(read(path), ingested_at=timestamp))
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        index = tc.get(API + "wiki/index").json()
        assert index["generation_id"] == "G1" and index["write_busy"] is False
        assert index["documents"] == tc.get(API + "docs").json()["documents"]
        assert [d["ingested_at"] for d in index["documents"]] == ["2026-10-01", None, None]
        for doc in index["documents"]:
            endpoint = API + "docs/" + doc["id"]
            assert tc.get(endpoint).json() == dict(doc, generation_id="G1")
            data = tc.get(endpoint + "/versions").json()
            assert data["current_compile_id"] == doc.get("compile_id")
            v, = data["versions"]
            assert v["ingested_at"] == doc["ingested_at"] and v["approval_status"] == "unreviewed"
        for endpoint in ("graph", "consistency"):
            assert tc.get(API + endpoint).json()["generation_id"] == "G1"
    assert "latest_job" not in PublishedSnapshotReader(tmp_path).load().index["documents"][0]


def _interrupt(base, window):
    """Run in a separate process. Exit without unwinding transaction or lock scopes."""
    import os
    from api.runtime_guard import library_locks
    from fastapi import UploadFile
    from io import BytesIO

    cfg = load_compile_runtime_config(base)
    with library_locks(base, cfg.transaction_dir):
        snap = PublishedSnapshotReader(base).load()
        m = tx.prepare_manifest(base, "new_version", "a")
        if window == "W1":
            tx.write_staging_intent(base, m)
            put(cfg.transaction_dir / (".staging-v2-" + m.job_id) / "manifest.yaml",
                tx.serialize_v2_manifest(m))
            os._exit(71)
        folder = tx.stage_transaction(base, cfg, m)
        tx.persist_acceptance(base, m)
        if window == "W2":
            store.append_ledger(base / store.PUB / store.RESERVATIONS, store.reservation_line(tx._row(m)))
            os._exit(71)
        m = tx.allocate(base, folder, m)
        if window == "W3":
            os._exit(71)
        upload = engine._prepare_new_version(base, cfg, "a", UploadFile(BytesIO(b"offline")), "new.txt")
        engine.materialize(folder, snap, m, upload)
        m = engine._compile(base, cfg, folder, m)
        publish = store.publish_object

        def after_object(root, claim, *args):
            publish(root, claim, *args)
            if window == "W5-" + claim["target"].split("/")[0]:
                os._exit(71)

        store.publish_object = after_object
        changes = engine.build_generation(snap, folder, m, upload)
        write = tx.fs.durable_write_bytes

        def after_write(path, data, **kwargs):
            write(path, data, **kwargs)
            if (window in ("W6", "W10") and path.name == "manifest.yaml"
                    or window == "W7" and path.name == "current.yaml"):
                os._exit(71)

        def partial(path):
            (path / ".owner.yaml").unlink(missing_ok=True)
            os._exit(71)

        tx.fs.durable_write_bytes = after_write
        if window in ("W8", "W9"):
            tx.shutil.rmtree = partial
        if window == "W8":
            with tx.PUBLISH_STATE_LOCK:
                tx._rollback(base, cfg, folder, m)
        else:
            engine._commit(base, cfg, folder, m, changes)


@pytest.mark.parametrize("window", ["W1", "W2", "W3", "W5-versions", "W5-derived", "W5-generations",
                                    "W6", "W7", "W8", "W9", "W10"])
def test_replacement_real_exit(tmp_path, window, monkeypatch):
    install_offline_compiler(tmp_path, monkeypatch)
    cfg = setup_library(tmp_path)
    start(tmp_path)
    root = tmp_path / store.PUB
    before = snapshot(root / "generations/G1")
    script = """import sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_publish_new_version_and_dual_state import _interrupt
_interrupt(Path(sys.argv[1]), sys.argv[2])
"""
    assert subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path), window],
                          timeout=120).returncode == 71
    if window in ("W6", "W7", "W10"):
        snap = PublishedSnapshotReader(tmp_path).load()
        assert snap.write_busy and snap.row["generation_id"] == "G1"
        assert snap.active_job["state"] == "RUNNING" and snap.active_job["generation_id"] is None
        assert snap.versions("a")["current_doc_version_id"] == "V1"
        assert read(root / "current.yaml")["generation_id"] == ("G2" if window == "W7" else "G1")
        folder = cfg.transaction_dir / snap.active_job["job_id"]
        old = tx.load_v2_manifest(folder)
    if window in ("W8", "W9"):
        intent = read(tmp_path / tx.CLEANUP_INTENT)
        assert intent["phase"] == ("object_cleanup" if window == "W8" else "quarantine_cleanup")
        if window == "W9":
            assert store.verify_static(tmp_path, strict_accepted=True)["generation_id"] == "G2"
    assert resume(tmp_path) == resume(tmp_path) == "v2_active"
    snap = PublishedSnapshotReader(tmp_path).load()
    assert not snap.write_busy and snapshot(root / "generations/G1") == before
    committed = window in ("W6", "W7", "W9", "W10")
    assert snap.documents["a"]["doc_version_id"] == ("V2" if committed else "V1")
    assert (root / "versions/a/V2").exists() == committed
    assert (root / "derived/a/V2/C2").exists() == committed
    assert (root / "generations/G2").exists() == committed
    if window == "W10":
        with client(tmp_path) as tc:
            assert tc.delete(API + "docs/b").json()["generation_id"] == "G3"
        put(folder / "manifest.yaml", tx.serialize_v2_manifest(old))
        snap = PublishedSnapshotReader(tmp_path).load()
        assert snap.busy and snap.active_job is None and snap.row["generation_id"] == "G3"
        assert resume(tmp_path) == "v2_active"
        assert store.verify_static(tmp_path)["generation_id"] == "G3"


def test_w4_live_replacement_worker_identity(tmp_path):
    cfg = setup_library(tmp_path)
    start(tmp_path)
    m = tx.prepare_manifest(tmp_path, "new_version", "a")
    folder = tx.stage_transaction(tmp_path, cfg, m)
    m = tx.allocate(tmp_path, folder, m)
    with _test_compiler(tmp_path, children=False) as (worker, _, record):
        tx.transition(folder, m, "RUNNING", process=record)
        assert worker.poll() is None
        assert resume(tmp_path) == "v2_active" and worker.wait(timeout=10) is not None
    assert read(tx._receipt(tmp_path, m))["state"] == "ROLLED_BACK"
    assert resume(tmp_path) == "v2_active"


@pytest.mark.parametrize("existing,point_a", [(False, False), (True, False), (True, True)])
def test_first_upload(tmp_path, monkeypatch, existing, point_a):
    from scripts.ingest import _allocate_doc_id
    install_offline_compiler(tmp_path, monkeypatch)
    legacy(tmp_path, ["compiled"] if existing else [])
    tx.bootstrap(tmp_path, seed_mode="empty")
    doc = _allocate_doc_id({"a"} if existing else set())
    if point_a:
        failed = read(rollback(tmp_path, "upload", doc))
    with client(tmp_path) as tc:
        res = post(tc, "upload", b"first").json()
        assert res["doc_id"] == doc
        detail = tc.get(API + "docs/" + doc).json()
        assert (detail["doc_version_id"], detail["compile_id"]) == ("V1", "C1")
        assert detail["latest_job"]["job_id"] == res["job_id"]
        assert read(tmp_path / store.PUB / f"versions/{doc}/V1/meta.yaml")["approval_status"] == "unreviewed"
        if point_a:
            recent, = tc.get(API + "wiki/index").json()["recent_unpublished_jobs"]
            assert recent["job_id"] == failed["job_id"] and set(recent) == DTO
            assert len(tc.get(API + "jobs/" + failed["job_id"]).json()) == 7
        assert tc.get(API + "ready").status_code == 200


def test_old_physical_order_before_cutoff(tmp_path):
    setup_library(tmp_path)
    start(tmp_path)
    path = rollback(tmp_path, "upload", "X", "B")
    row = read(path)
    path.unlink()
    for i in range(11):
        jid = "f"*32 if not i else f"{i:032x}"
        put(path.with_name(jid + ".yaml"), dict(row, job_id=jid, doc_id=f"Y{i}" if i else "X",
                                                allocated_ids=[] if i else ["X"]))
    recent = PublishedSnapshotReader(tmp_path).load().recent_unpublished_jobs
    assert len(recent) == 10 and {r["doc_id"] for r in recent} == {f"Y{i}" for i in range(1, 11)}


def test_replacement_graph_edges_ontology_and_immutable_history(tmp_path, monkeypatch):
    from test_app_v2_closure import old_client, install_graph_compiler
    install_graph_compiler(tmp_path, monkeypatch)
    legacy(tmp_path, ["compiled"] * 3)
    put(tmp_path / "seed.yaml", {"ontology_tree": [{"term": "root", "children": [{"term": "seed"}]}]})
    put(tmp_path / "meta/ontology/a.ontology.yaml", dict(doc_id="a", ontology_nodes=[
        dict(term="retired", parent="root"), dict(term="bridge", parent="root", definition="old")]))
    put(tmp_path / "meta/ontology/b.ontology.yaml", dict(doc_id="b", ontology_nodes=[
        dict(term="peer", parent="bridge", grandparent="root")]))
    put(tmp_path / "meta/relations/knowledge_graph.yaml", {"edges": [
        dict(source="a", target="b", type="old"), dict(source="b", target="a", type="old"),
        dict(source="b", target="c", type="cites"), dict(source="c", target="b")]})
    put(tmp_path / "meta/ontology/entity_relations.yaml", {"edges": [
        dict(source="x", target="y", doc_id=d, type="supports") for d in "ab"]})
    start(tmp_path)
    root = tmp_path / store.PUB
    immutable = [root / p for p in ("generations/G1", "versions/a/V1", "derived/a/V1/C1")]
    before = list(map(snapshot, immutable))
    reader = PublishedSnapshotReader(tmp_path)
    first = reader.load()
    with client(tmp_path) as tc, old_client(tmp_path, monkeypatch) as old:
        for generation in ("G1", "G2"):
            if generation == "G2":
                version(tc, "a", b"updated")
            g = tc.get(API + "graph").json()
            assert old.get(API + "graph").json() == g and g["generation_id"] == generation
            assert [e["type"] for e in g["edges"] if e["source"] == "c"] == ["relates_to"]
    snap = reader.load()
    assert list(map(snapshot, immutable)) == before
    assert snap.documents["a"] == dict(status="compiled", doc_version_id="V2", compile_id="C2",
                                       original_present=True)
    assert snap.kg["edges"][:-1] == first.kg["edges"][2:]
    assert "type" not in read(root / "generations/G2/knowledge_graph.yaml")["edges"][1]
    edge = snap.kg["edges"][-1]
    assert [edge[k] for k in ("source", "target", "type", "source_compile_id", "target_compile_id")] == [
        "a", "b", "same_topic", "C2", "C1"]
    assert snap.entity["edges"][:-1] == first.entity["edges"][1:]
    edge = snap.entity["edges"][-1]
    assert (edge["doc_id"], edge["doc_compile_id"], edge["type"]) == ("a", "C2", "depends_on")
    assert snap.ontology == store.rebuild_active_ontology(root, snap.row["seed_sha256"],
                                                         snap.documents, first.ontology)
    tree, = snap.ontology["ontology_tree"]
    branches = {n["term"]: n for n in tree["children"]}
    assert tree["term"] == "root" and set(branches) == {"bridge", "seed", "fresh"}
    assert branches["bridge"]["definition"] == "" and branches["bridge"]["children"][0]["term"] == "peer"
    assert branches["fresh"]["children"][0]["term"] == "leaf"


def test_hash_selects_smallest_current_match_and_falls_back(tmp_path, monkeypatch):
    install_offline_compiler(tmp_path, monkeypatch)
    legacy(tmp_path, ["compiled", "compiled"])
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        version(tc, "b", b"original-a")
        version(tc, "a", b"second")
        assert post(tc, "upload", b"original-a").json()["doc_id"] == "b"
        version(tc, "b", b"second")
        version(tc, "b", b"second")
        for url in ("upload", "ingest"):
            assert post(tc, url, b"second").json()["doc_id"] == "a"
        assert tc.delete(API + "docs/a").status_code == 200
        assert post(tc, "ingest", b"second").json()["doc_id"] == "b"
        assert post(tc, "docs/a/versions", b"third").status_code == 404
        assert tc.get(API + "docs/a/versions").status_code == 404
        assert tc.delete(API + "docs/b").status_code == 200
        result = post(tc, "upload", b"second").json()
        assert not result["skipped"] and result["doc_id"] not in ("a", "b")


def test_current_hash_and_index_proof(tmp_path, monkeypatch):
    install_offline_compiler(tmp_path, monkeypatch)
    setup_library(tmp_path)
    start(tmp_path)
    root = tmp_path / store.PUB
    build = engine.build_generation
    rejected = []

    def stale(snap, folder, m, upload):
        path = folder / "sandbox/wiki/index.yaml"
        index = read(path)
        store._by_id(index["documents"])["a"]["file_hash"] = snap.metadata["a"]["file_hash"]
        put(path, index)
        with pytest.raises(PublishError, match="index_hash_mismatch"):
            build(snap, folder, m, upload)
        rejected.append(m.job_id)
        raise PublishError("index_hash_mismatch")

    with client(tmp_path) as tc:
        with monkeypatch.context() as mp:
            mp.setattr(engine, "build_generation", stale)
            res = post(tc, "docs/a/versions", b"changed").json()
            assert rejected == [res["job_id"]]
            assert tc.get(API + "jobs/" + res["job_id"]).json()["state"] == "ROLLED_BACK"
        version(tc, "a", b"changed")
        for entry in (tc.get(API + "docs/a").json(), tc.get(API + "docs/a/versions").json()["versions"][0],
                      store._by_id(tc.get(API + "wiki/index").json()["documents"])["a"]):
            assert entry["file_hash"] == "sha256:" + store.sha(b"changed")
        assert post(tc, "upload", b"changed").json()["doc_id"] == "a"
        assert not post(tc, "upload", b"original-a").json()["skipped"]
        for doc in "bc":
            version(tc, doc, b"changed")
            assert tc.get(API + "docs/" + doc).json()["original_present"] is True
    previous, row = store.history_rows(root)[:2]
    path = root / "generations" / row["generation_id"] / "index.yaml"
    index = read(path)
    store._by_id(index["documents"])["a"]["file_hash"] = "sha256:" + store.sha(b"original-a")
    put(path, index)
    with pytest.raises(PublishError, match="index_hash_mismatch"):
        store.verify_delta(root, previous, row)
    manifest = path.parent / "generation.yaml"
    generation = read(manifest)
    generation["files"]["index.yaml"] = store.sha(path.read_bytes())
    put(manifest, generation)
    history = store.history_rows(root)
    history[1]["generation_sha256"] = store.sha(manifest.read_bytes())
    put(root / "applied_history.yaml", history)
    put(tmp_path / store.RECEIPTS / "terminal" / (row["job_id"] + ".yaml"), history[1])
    with pytest.raises(PublishError, match="index_hash_mismatch"):
        store.verify_static(tmp_path)


def test_http_gate_before_parsing_and_cleanup(tmp_path, monkeypatch):
    from scripts.ingest import prepare_ingest
    legacy(tmp_path)
    unmanaged = TestClient(create_app(base_dir=tmp_path, allow_path_override=True, allow_unmanaged=True))
    assert unmanaged.post(API + "docs/a/versions").status_code == 409
    with client(tmp_path) as tc:
        r = tc.post(API + "docs/a/versions")
        assert r.status_code == 409 and r.json()["detail"]["code"] == "v2_publish_required"
        assert tc.get(API + "docs/a/versions").status_code == 404
    tx.bootstrap(tmp_path, seed_mode="empty")
    with pytest.raises(ValueError, match="mutually exclusive"):
        prepare_ingest(tmp_path / "raw/a.txt", existing_doc_ids=set(), doc_id="a")
    with client(tmp_path) as tc:
        assert post(tc, "docs/unknown/versions", b"text").status_code == 404
        assert post(tc, "docs/a/versions", b"text", "bad.exe").status_code == 422
        assert post(tc, "docs/a/versions", "\u3000".encode()).status_code == 422
        with monkeypatch.context() as mp:
            mp.setattr(engine, "materialize", lambda *args: 1/0)
            r = post(tc, "docs/a/versions", b"good")
            assert r.status_code == 503 and r.json()["detail"]["code"] == "compile_transaction_unavailable"
            assert tc.get(API + "ready").status_code == 200
        monkeypatch.setattr(tx, "cleanup_intake", lambda *args: 1/0)
        assert post(tc, "docs/a/versions", b"text").status_code == 503
        assert tc.post(API + "docs/a/versions").json()["detail"]["code"] == "recovery_required"


@pytest.mark.parametrize("bad_type", [None, 123])
def test_invalid_legacy_graph_never_projected(tmp_path, monkeypatch, bad_type):
    from test_app_v2_closure import old_client
    legacy(tmp_path, ["compiled"] * 2)
    tx.bootstrap(tmp_path, seed_mode="empty")
    root = tmp_path / store.PUB
    gen = root / "generations/G1"
    row = store.verify_static(tmp_path)
    with client(tmp_path) as tc, old_client(tmp_path, monkeypatch) as old:
        # Keep all file digests consistent to exercise semantic admission, not a stale hash.
        path = gen / "knowledge_graph.yaml"
        put(path, {"edges": [dict(source="a", target="b", type=bad_type)]})
        manifest = read(gen / "generation.yaml")
        manifest["files"][path.name] = store.sha(path.read_bytes())
        put(gen / "generation.yaml", manifest)
        row["generation_sha256"] = store.sha((gen / "generation.yaml").read_bytes())
        put(root / "current.yaml", row)
        put(root / "applied_history.yaml", [row])
        put(tmp_path / store.RECEIPTS / "terminal" / (row["job_id"] + ".yaml"), row)
        for server in (old, tc):
            result = server.get(API + "graph")
            assert result.status_code == 503 and result.json()["detail"]["code"] == "recovery_required"


def test_w9_quarantine_busy_without_active_job(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    install_offline_compiler(tmp_path, monkeypatch)
    setup_library(tmp_path)
    start(tmp_path)
    waiting, release = Event(), Event()
    remove = tx._safe_remove

    def pause(path):
        if path.name.startswith(".cleanup-v2-"):
            waiting.set()
            assert release.wait(60)
        remove(path)

    monkeypatch.setattr(tx, "_safe_remove", pause)
    with client(tmp_path) as tc, ThreadPoolExecutor(1) as pool:
        task = pool.submit(version, tc, "a", b"new")
        try:
            assert waiting.wait(60)
            data = tc.get(API + "wiki/index").json()
            assert data["active_job"] is None and data["write_busy"] and data["generation_id"] == "G2"
            response = tc.post(API + "docs/a/versions")
            assert response.status_code == 409 and response.json()["detail"]["code"] == "knowledge_base_busy"
        finally:
            release.set()
        assert task.result()["generation_id"] == "G2"


def test_multiple_compiles_and_numeric_version_order(tmp_path, monkeypatch):
    from dataclasses import replace
    install_offline_compiler(tmp_path, monkeypatch)
    setup_library(tmp_path)
    start(tmp_path)
    with client(tmp_path) as tc:
        for _ in range(2):
            result = tc.post(API + "docs/a/recompile").json()
            assert tc.get(API + "jobs/" + result["job_id"]).json()["state"] == "COMMITTED"
        version(tc, "a", b"new")
        rows = tc.get(API + "docs/a/versions").json()["versions"]
        assert [(r["doc_version_id"], r["first_generation_id"], r["compile_id"]) for r in rows] == [
            ("V2", "G4", "C4"), ("V1", "G1", "C3")]
    snap = PublishedSnapshotReader(tmp_path).load()
    tip = snap.history_views[-1]
    later = replace(tip, generation_id="G12", documents={"a": dict(tip.documents["a"], doc_version_id="V10")},
                    version_metas={("a", "V10"): {}})
    projected = replace(snap, history_views=(*snap.history_views, later),
                        generation=dict(snap.generation, documents=later.documents))
    versions = projected.versions("a")["versions"]
    assert [v["doc_version_id"] for v in versions] == ["V10", "V2", "V1"]
    assert [v["is_current"] for v in versions] == [True, False, False]


def test_w3_scheduled_orphan_not_signalled(tmp_path):
    cfg = setup_library(tmp_path)
    start(tmp_path)
    m = tx.prepare_manifest(tmp_path, "new_version", "a")
    folder = tx.stage_transaction(tmp_path, cfg, m)
    tx.allocate(tmp_path, folder, m)
    with _test_compiler(tmp_path, children=False) as (worker, _, _):
        before = snapshot(tmp_path)
        with pytest.raises(PublishError, match="orphan_compiler"):
            resume(tmp_path)
        assert worker.poll() is None and snapshot(tmp_path) == before
    assert resume(tmp_path) == "v2_active"
    assert read(tx._receipt(tmp_path, m))["state"] == "ROLLED_BACK"
