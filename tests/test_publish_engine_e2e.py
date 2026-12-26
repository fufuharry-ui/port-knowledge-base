import os

import pytest
from fastapi.testclient import TestClient
from api.main import create_app
from api.publish_transactions import bootstrap
from api.publish_store import PUB, verify_static
from test_publish_store_and_allocations import legacy, put


@pytest.fixture
def library(tmp_path):
    legacy(tmp_path)
    first = bootstrap(tmp_path, seed_mode="empty")
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as client:
        yield client, first, tmp_path


def test_delete_and_job_receipts(library):
    client, first, base = library
    assert client.get("/api/v1/jobs/" + first["job_id"]).json()["generation_id"] == "G1"
    assert client.get("/api/v1/jobs/unknown").status_code == 404
    assert client.post("/api/v1/docs/c/recompile").status_code == 422
    for n, doc in enumerate("abc", 2):
        result = client.delete("/api/v1/docs/" + doc).json()
        assert result["generation_id"] == "G" + str(n)
        assert result["base_generation_id"] == "G" + str(n-1)
        job = client.get("/api/v1/jobs/" + result["job_id"]).json()
        assert job["state"] == "COMMITTED" and job["generation_id"] == result["generation_id"]
        assert not (job.keys() & {"process", "sandbox_relpath", "owned_claims", "library_id"})
        assert client.get("/api/v1/docs/" + doc).status_code == 404
        assert (base / PUB / "versions" / doc / "V1/meta.yaml").exists()
    assert (base / PUB / "derived/a/V1/C1/summary.yaml").exists()
    assert verify_static(base)["generation_id"] == "G4"


def install_offline_compiler(base, monkeypatch):
    """Real worker and pipe, local provider boundary. No model endpoint."""
    import shutil
    from pathlib import Path
    for name in ("api", "scripts"):
        shutil.copytree(Path(__file__).resolve().parents[1] / name, base / name,
                        ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    (base / "openai.py").write_text("""
from types import SimpleNamespace as NS
import json

class OpenAI:
    def __init__(self, **kw):
        self.chat = NS(completions=self)

    def create(self, **kw):
        data = dict(abstract="offline", key_points=[], ontology_nodes=[], relations=[])
        return NS(choices=[NS(message=NS(content=json.dumps(data)))])
""", encoding="utf8")


def test_real_pipe_recompile_upload_deleted_hash_and_g1_edges(tmp_path, monkeypatch):
    from api.publish_reader import PublishedSnapshotReader
    from api.publish_binding import read
    from test_publish_locks_and_binding import snapshot
    install_offline_compiler(tmp_path, monkeypatch)
    legacy(tmp_path, ["compiled"]*3)
    put(tmp_path / "meta/relations/knowledge_graph.yaml", {"edges": [
        dict(source="b", target="a", type="same_topic"), dict(source="b", target="c", type="same_topic")]})
    put(tmp_path / "meta/ontology/entity_relations.yaml", {"edges": [
        dict(source="x", target="y", doc_id=k, type="supports") for k in "ab"]})
    put(tmp_path / "meta/relations/b.relations.yaml",
        dict(doc_id="b", relations=[dict(target_doc_id="a", type="same_topic")]))
    bootstrap(tmp_path, seed_mode="empty")
    before = snapshot(tmp_path / "raw")
    reader = PublishedSnapshotReader(tmp_path)
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        for i, doc in enumerate("ac", 1):
            data = tc.post("/api/v1/docs/" + doc + "/recompile").json()
            assert data["base_generation_id"] == f"G{i}" and "generation_id" not in data
            job = tc.get("/api/v1/jobs/" + data["job_id"]).json()
            assert job["state"] == "COMMITTED", job
            snap = reader.load()
            assert snap.documents[doc]["compile_id"] == "C2"
            assert snap.entity["edges"] == [dict(source="x", target="y", doc_id="b", type="supports",
                                                  confidence=1.0, doc_compile_id="C1")]
            assert snap.kg["edges"] == ([dict(source="b", target="c", type="same_topic",
                confidence=1.0, source_compile_id="C1", target_compile_id="C1")] if i == 1 else [])
        upload = {"file": ("example.txt", b"original-a")}
        assert tc.post("/api/v1/upload", files=upload).json()["job_id"] is None
        assert tc.delete("/api/v1/docs/a").json()["generation_id"] == "G4"
        data = tc.post("/api/v1/ingest", files=upload).json()
        assert data["skipped"] is False and data["doc_id"] != "a" and "generation_id" not in data
        job = tc.get("/api/v1/jobs/" + data["job_id"]).json()
        assert job["state"] == "COMMITTED" and job["generation_id"] == "G5"
        assert tc.post("/api/v1/upload", files=upload).json()["doc_id"] == data["doc_id"]
    assert snapshot(tmp_path / "raw") == before
    assert read(tmp_path / PUB / "generations/G1/generation.yaml")["documents"]["a"]["compile_id"] == "C1"


def test_skeleton_retains_only_necessary_paths(tmp_path):
    from api.publish_reader import PublishedSnapshotReader
    legacy(tmp_path, ["compiled"]*2)
    put(tmp_path / "meta/ontology/a.ontology.yaml", dict(doc_id="a", ontology_nodes=[
        dict(term="root"), dict(term="shared", parent="root", definition="private"), dict(term="unused")]))
    put(tmp_path / "meta/ontology/b.ontology.yaml", dict(doc_id="b", ontology_nodes=[
        dict(term="child", parent="shared", grandparent="root", definition="kept")]))
    bootstrap(tmp_path, seed_mode="empty")
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        assert tc.delete("/api/v1/docs/a").status_code == 200
        tree = PublishedSnapshotReader(tmp_path).load().ontology
        assert tree["total_nodes"] == 3
        node = tree["ontology_tree"][0]["children"][0]
        assert node["definition"] == "" and node["children"][0]["definition"] == "kept"
        assert tc.delete("/api/v1/docs/b").status_code == 200
        assert tc.get("/api/v1/ontology").json()["total_nodes"] == 0


def test_placeholder_upgrade_and_explicit_parent_conflict(tmp_path):
    from api import publish_store as s
    from api.publish_binding import PublishError
    seed = s.sha(s.EMPTY_SEED)
    put(tmp_path / f"seeds/{seed}.yaml", {"ontology_tree": [{"term":"root"}]})
    docs = {"a":dict(status="compiled", doc_version_id="V1", compile_id="C1")}
    path = tmp_path / "derived/a/V1/C1/ontology.yaml"
    child = dict(term="leaf", parent="shared", grandparent="root")
    put(path, dict(doc_id="a", ontology_nodes=[child]))
    tree = s.rebuild_active_ontology(tmp_path, seed, docs, {"ontology_tree":[]})
    assert tree["total_nodes"] == 3
    parent = dict(term="shared", parent="root", definition="real")
    put(path, dict(doc_id="a", ontology_nodes=[child, parent]))
    tree = s.rebuild_active_ontology(tmp_path, seed, docs, tree)
    assert tree["ontology_tree"][0]["children"][0]["definition"] == "real"
    for bad in (dict(child, grandparent="elsewhere"), dict(child, parent="leaf", grandparent=None)):
        put(path, dict(doc_id="a", ontology_nodes=[bad, parent]))
        with pytest.raises(PublishError):
            s.rebuild_active_ontology(tmp_path, seed, docs, tree)


@pytest.mark.parametrize("score", [True, False, "0.8", -1, 1.1, float("inf"), float("nan")])
def test_new_edge_confidence_is_strict(score):
    from api.publish_store import normalize_edges
    from api.publish_binding import PublishError
    with pytest.raises(PublishError):
        normalize_edges([dict(source="x", target="y", doc_id="a", confidence=score)],
                        {"a":dict(status="compiled", compile_id="C1")}, True, fresh=True)


def test_upload_exception_before_return_and_startup_cleanup(library, monkeypatch):
    from api import upload_intake, publish_transactions as tx
    from api.runtime_guard import load_compile_runtime_config
    tc, _, base = library
    cfg = load_compile_runtime_config(base)

    def broken(*args, **kwargs):
        path = cfg.upload_intake_dir / ".staging-intake"
        path.mkdir(parents=True)
        (path / "payload.txt").write_text("untrusted")
        raise OSError("private")

    with monkeypatch.context() as mp:
        mp.setattr(upload_intake, "stage_upload", broken)
        mp.setattr(tx, "_safe_remove", lambda _: (_ for _ in ()).throw(OSError()))
        res = tc.post("/api/v1/upload", files={"file":("x.txt", b"x")})
        assert res.status_code == 503 and "private" not in res.text
        assert tc.get("/api/v1/ready").status_code == 503
    assert tx.recover_library(base, cfg) == "v2_active"
    assert not list(cfg.upload_intake_dir.iterdir())


def test_p6a_real_running_reads_and_write_exclusion(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from socketserver import BaseRequestHandler, TCPServer
    from threading import Event, Thread
    from api.publish_transactions import load_v2_manifest
    from api.runtime_guard import load_compile_runtime_config
    from api import process_tree

    entered, release = Event(), Event()

    class ProviderBarrier(BaseRequestHandler):
        def handle(self):
            entered.set()
            if release.wait(60):
                self.request.sendall(b"1")

    install_offline_compiler(tmp_path, monkeypatch)
    legacy(tmp_path)
    bootstrap(tmp_path, seed_mode="empty")
    cfg = load_compile_runtime_config(tmp_path)
    with TCPServer(("127.0.0.1", 0), ProviderBarrier) as gate:
        with (tmp_path / "openai.py").open("a", encoding="utf8") as provider:
            provider.write(f"""
import socket
_create = OpenAI.create
def blocked(self, **kw):
    with socket.create_connection({gate.server_address!r}, timeout=65) as channel:
        assert channel.recv(1) == b"1"
    return _create(self, **kw)
OpenAI.create = blocked
""")
        thread = Thread(target=gate.serve_forever, daemon=True)
        thread.start()
        try:
            with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc, \
                    ThreadPoolExecutor(1) as pool:
                job = pool.submit(tc.post, "/api/v1/docs/a/recompile")
                try:
                    assert entered.wait(45)
                    manifest, = cfg.transaction_dir.glob("*/manifest.yaml")
                    folder = manifest.parent
                    m = load_v2_manifest(folder)
                    assert m.state == "RUNNING" and m.base_generation_id == "G1"
                    identity = process_tree.ProcessIdentity(**m.process)
                    assert process_tree.verify_process_identity(identity).status == "verified"
                    for _ in range(2):
                        assert tc.get("/api/v1/ready").status_code == 200
                        assert tc.get("/api/v1/jobs/" + m.job_id).json()["state"] == "RUNNING"
                        doc = tc.get("/api/v1/docs/a")
                        assert doc.status_code == 200 and doc.json()["compile_id"] == "C1"
                        assert tc.delete("/api/v1/docs/b").status_code == 409
                        assert tc.post("/api/v1/docs/a/recompile").status_code == 409
                    assert not job.done()
                finally:
                    release.set()
                assert job.result(timeout=60).json()["job_id"] == m.job_id
                result = tc.get("/api/v1/jobs/" + m.job_id).json()
                assert result["state"] == "COMMITTED" and result["generation_id"] == "G2"
                assert tc.get("/api/v1/docs/a").json()["compile_id"] == "C2"
        finally:
            release.set()
            gate.shutdown()
            thread.join(10)


@pytest.mark.parametrize("semantic", [True, False])
def test_p6a_ready_after_clean_rollback(library, monkeypatch, semantic):
    from api import publish_engine as engine
    from api.publish_binding import PublishError
    tc, _, base = library
    jobs = []

    def fail(snapshot, folder, manifest):
        jobs.append(manifest.job_id)
        if semantic:
            raise PublishError("grandparent_conflict")
        raise OSError("private " + str(folder))

    monkeypatch.setattr(engine, "build_generation", fail)
    response = tc.delete("/api/v1/docs/a")
    assert tc.get("/api/v1/ready").status_code == 200
    assert verify_static(base)["generation_id"] == "G1"
    status = tc.get("/api/v1/jobs/" + jobs[0])
    assert status.status_code == 200
    assert status.json() == dict(job_id=jobs[0], kind="delete", doc_id="a", state="ROLLED_BACK",
                                 base_generation_id="G1", generation_id=None, error_code="compile_failed")
    assert "private" not in response.text and "grandparent_conflict" not in response.text
    assert response.status_code == (422 if semantic else 503)
    assert response.json() == {"detail": {"code": "invalid_ontology" if semantic
                                           else "compile_transaction_unavailable"}}


def test_p6a_jobs_and_missing_raw(library):
    tc, _, base = library
    for token in ("..", "%2e%2e", "CON", "..%2Fsecret", "%2e%2e%5Csecret"):
        assert tc.get("/api/v1/jobs/" + token, follow_redirects=False).status_code == 404
    for generation in ("G1", "G2"):
        assert verify_static(base)["generation_id"] == generation
        assert tc.get("/api/v1/docs/c").json()["status"] == "legacy_error"
        result = tc.post("/api/v1/docs/c/recompile")
        assert result.status_code == 422 and result.json()["detail"] == "missing_raw_text"
        if generation == "G1":
            assert tc.delete("/api/v1/docs/b").status_code == 200
    (base / PUB / "versions/a/V1/raw.txt").unlink()
    assert tc.post("/api/v1/docs/a/recompile").status_code == 503
    assert tc.get("/api/v1/ready").status_code == 503


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup retry")
@pytest.mark.parametrize("code,denials", [(5, 1), (32, 2), (5, 100), (87, 1)])
def test_p6a_windows_cleanup_retry(library, monkeypatch, code, denials):
    from api import publish_transactions as tx
    tc, _, base = library
    original = tx.shutil.rmtree
    from types import SimpleNamespace
    calls, delays = [], []

    def denied(path, *args, **kwargs):
        assert not kwargs.get("ignore_errors")
        calls.append(path)
        if len(calls) <= denials:
            err = PermissionError("private")
            err.winerror = code
            raise err
        return original(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(tx.shutil, "rmtree", denied)
        mp.setattr(tx, "time", SimpleNamespace(sleep=delays.append))
        response = tc.delete("/api/v1/docs/a")
    assert len(delays) == len(calls) - 1 and sum(delays) <= 0.5
    assert all(delay > 0 for delay in delays)
    ready = tc.get("/api/v1/ready")
    if code == 87 or denials > 5:
        assert len(calls) == (1 if code == 87 else 6)
        assert (base / tx.CLEANUP_INTENT).exists()
        assert response.status_code == ready.status_code == 503
        assert response.json() == {"detail": {"code": "recovery_required"}}
    else:
        assert len(calls) == denials + 1 and len(set(calls)) == 1
        assert response.status_code == ready.status_code == 200
        assert not (base / tx.CLEANUP_INTENT).exists()
