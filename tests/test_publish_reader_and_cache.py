import os
from contextlib import contextmanager, nullcontext

import pytest
from api.publish_store import PUB
from test_publish_engine_e2e import library


def test_snapshot_ignores_live_files_but_detects_mutation(library):
    tc, _, base = library
    (base / "wiki/index.yaml").write_bytes(b"[")
    (base / "raw/a.txt").unlink()
    assert tc.get("/api/v1/health").json()["doc_count"] == 1
    assert tc.get("/api/v1/docs/a").json()["status"] == "compiled"
    assert tc.get("/api/v1/graph").json()["nodes"][0]["id"] == "a"
    assert tc.get("/api/v1/wiki/index").json()["total_docs"] == 3
    (base / PUB / "versions/a/V1/raw.txt").write_bytes(b"tampered")
    assert tc.get("/api/v1/search/stream?q=t").status_code == 503
    assert tc.get("/api/v1/health").status_code == 200


def test_cache_scope_concurrency_and_g1_fill(library, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from scripts import search
    from api.publish_reader import PublishedSnapshotReader, bind_snapshot
    tc, _, base = library
    reader = PublishedSnapshotReader(base)
    old = reader.load()
    assert tc.delete("/api/v1/docs/b").status_code == 200
    current = reader.load()
    barrier = threading.Barrier(2, timeout=30)
    calls = []

    def score(*args, **kw):
        calls.append(1)
        barrier.wait()
        return {"scores":[{"doc_id":"a","score":0.9}]}

    def run(snap):
        with bind_snapshot(snap):
            return search.layer2_score("shared", [{"id":"a"}], None, "local")

    monkeypatch.setattr(search, "llm_call_json", score)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(run, [old,current])) == [[{"id":"a"}]]*2
    assert run(old) == run(current) and len(calls) == 2
    with bind_snapshot(current), pytest.raises(search.CacheScopeConflict):
        search.layer2_score("shared", [{"id":"a"}], None, "local", cache_scope=old.cache_scope)


def test_sse_bound_after_generation_switch(library):
    import asyncio
    from api.publish_reader import PublishedSnapshotReader, active_snapshot, bound_stream
    tc, _, base = library
    snap = PublishedSnapshotReader(base).load()

    async def events():
        assert active_snapshot() is snap
        yield snap.row["generation_id"]
        yield active_snapshot().texts["a"]

    async def run():
        stream = bound_stream(events(), snap)
        assert await anext(stream) == "G1"
        assert tc.delete("/api/v1/docs/a").status_code == 200
        assert await anext(stream) == "original-a"
        await stream.aclose()
        assert active_snapshot() is None
    asyncio.run(run())


def test_qa_truncation_reuses_only_used_sources(tmp_path, monkeypatch):
    import json
    import api.main as api
    from scripts import search
    from api.publish_transactions import bootstrap
    from fastapi.testclient import TestClient
    from test_publish_store_and_allocations import legacy

    legacy(tmp_path, ["compiled"]*4)
    for doc in "abcd":
        (tmp_path / f"raw/{doc}.txt").write_text(doc*15000)
    bootstrap(tmp_path, seed_mode="empty")
    original, prompts, builds = search._build_layer3_context_detailed, [], []

    def counted(*args, **kw):
        data = original(*args, **kw)
        builds.append(data[0])
        return data

    def answer(client, model, system, user, **kwargs):
        prompts.append(user)
        yield "offline"

    monkeypatch.setattr(search, "_build_layer3_context_detailed", counted)
    monkeypatch.setattr(api, "get_llm_client", lambda: object())
    monkeypatch.setattr(api, "layer1_filter", lambda q,index,**kw: index["documents"])
    monkeypatch.setattr(api, "layer2_score", lambda q,candidates,*a,**kw: candidates)
    monkeypatch.setattr(search, "llm_call_text_stream", answer)
    with TestClient(api.create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        result = tc.post("/api/v1/qa", json={"query":"budget"})
        events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
        sources = next(e for e in events if e["type"]=="source")
        assert [r["doc_id"] for r in sources["citations"]] == list("abc")
        assert next(e for e in events if e["type"]=="entity")["ids"] == list("abc")
        assert len(prompts) == 1 and prompts == builds and "d"*100 not in prompts[0]


def test_operational_writes_cannot_alias_immutable_files(library, monkeypatch):
    from scripts import logger
    monkeypatch.setattr(logger, "global_logger", logger._DEFAULT_GLOBAL_LOGGER)
    from api.publish_binding import PublishError
    from api.publish_reader import check_output
    tc, _, base = library
    target = base / PUB / "versions/a/V1/raw.txt"
    log = base / "wiki/log.md"
    os.link(target, log)
    with pytest.raises(PublishError):
        check_output(base, log)
    with _linked_directory(base / "meta/consistency", target.parent):
        with pytest.raises(PublishError):
            check_output(base, base / "meta/consistency/new.yaml")
        assert tc.post("/api/v1/lint").json()["report"]["log_recorded"] is False
        assert target.read_bytes() == b"original-a"


def test_rf05_keeps_unaffected_pair_and_filters_all_views(tmp_path, audit_case, monkeypatch):
    from test_api import published_case
    import api.main as api
    app = published_case.__wrapped__
    (tmp_path / "originals").mkdir()
    case = app(tmp_path, audit_case)
    try:
        tc, _, a = next(case)
        monkeypatch.setattr(api, "get_llm_client", lambda: a.provider(a.response(a.row(),a.row("C"))))
        path = "/api/v1/consistency"
        assert tc.post(path).json()["publish_confirmed"]
        before = a.main.read_bytes()
        assert tc.delete("/api/v1/docs/doc_C").status_code == 200
        report = tc.get(path).json()
        assert report["input_current"] is False and report["total"] == report["candidates_checked"] == 1
        for key in ("pair_results","contradictions","effective_contradictions"):
            assert [r["doc_b"] for r in report[key]] == ["doc_B"]
        assert [r["doc_b"] for r in report["effective_pair_verdicts"].values()] == ["doc_B"]
        assert before == a.main.read_bytes()
    finally:
        case.close()


@contextmanager
def _linked_directory(path, destination):
    from test_publish_locks_and_binding import link_dir
    link_dir(path, destination)
    try:
        yield path
    finally:
        if os.name == "nt":
            path.rmdir()  # Remove the junction itself, never traverse its target.
        else:
            path.unlink()


@pytest.fixture
def offline_answers(monkeypatch):
    import api.main as api
    from api.publish_reader import active_snapshot
    from scripts import logger, search
    prompts, candidates = [], []

    def select(query, index, **kwargs):
        candidates.append((active_snapshot().row["generation_id"], [d["id"] for d in index["documents"]]))
        return index["documents"]

    def answer(client, model, system, user, **kwargs):
        prompts.append((active_snapshot().row["generation_id"], user))
        yield "offline [doc_fake]"

    for module in (api, search):
        monkeypatch.setattr(module, "layer1_filter", select)
        monkeypatch.setattr(module, "layer2_score", lambda q, docs, *a, **kw: docs)
    monkeypatch.setattr(api, "get_llm_client", lambda: object())
    monkeypatch.setattr(search, "llm_call_text_stream", answer)
    monkeypatch.setattr(logger, "global_logger", logger._DEFAULT_GLOBAL_LOGGER)
    return prompts, candidates


@pytest.mark.parametrize("binding", ["unbound", "published", "receipts", "junction"])
def test_p6a_log_physical_target(library, offline_answers, monkeypatch, binding):
    from scripts import search, logger
    from api.publish_binding import PublishError
    from api.publish_reader import PublishedSnapshotReader, bind_snapshot
    _, _, base = library
    snap = PublishedSnapshotReader(base).load()
    cwd = base / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    protected = base / (".runtime/job-receipts" if binding == "receipts" else PUB + "/versions/a/V1")
    alias = _linked_directory(cwd / "alias", protected) if binding == "junction" else nullcontext(protected)
    with bind_snapshot(snap), alias as directory:
        assert logger._log_directory.get() is None
        if binding == "unbound":
            search.search("safe-log", object(), verbose=False)
            assert not (cwd / "wiki/log.md").exists()
            assert "safe-log" in (base / "wiki/log.md").read_text(encoding="utf8")
        else:
            with logger.bind_log_directory(directory), pytest.raises(PublishError, match="unsafe_output"):
                search.search("reject", object(), verbose=False)
            assert not (protected / "log.md").exists()
        assert logger._log_directory.get() is None


def test_p6a_catalog_only_and_synchronous_sources(library, offline_answers):
    from scripts import consistency
    tc, _, base = library
    for endpoint in ("docs", "wiki/index"):
        docs = tc.get("/api/v1/" + endpoint).json()["documents"]
        assert {d["id"]:d["status"] for d in docs} == dict(a="compiled", b="legacy_raw", c="legacy_error")
    assert tc.get("/api/v1/health").json()["doc_count"] == 1
    assert [d["id"] for d in tc.get("/api/v1/graph").json()["nodes"]] == ["a"]
    assert tc.post("/api/v1/lint").json()["report"]["contradictions_total_docs"] == 1
    inputs = consistency._inputs(base, "offline")
    assert list(inputs.evidence) == ["a"] and not inputs.candidates
    result = tc.post("/api/v1/search", json={"query":"test"}).json()
    assert result["sources"] == [{"doc_id":"a", "title":"Titlea"}]
    prompts, candidates = offline_answers
    assert candidates == [("G1", ["a"])]
    assert len(prompts) == 1 and "original-a" in prompts[0][1] and "original-b" not in prompts[0][1]


@pytest.mark.parametrize("qa", [False, True])
def test_p6a_http_sse_switch_during_iteration(tmp_path, monkeypatch, offline_answers, qa):
    import asyncio
    import json
    import socket
    import threading
    import httpx
    import uvicorn
    import api.main as api
    from api.publish_transactions import bootstrap
    from test_publish_store_and_allocations import legacy

    legacy(tmp_path)
    bootstrap(tmp_path, seed_mode="empty")
    started, paused, resume = (threading.Event() for _ in range(3))
    original = api.bound_stream

    async def gated(events, snap):
        async for event in original(events, snap):
            yield event
            if not paused.is_set():
                paused.set()
                assert await asyncio.to_thread(resume.wait, 60)

    monkeypatch.setattr(api, "bound_stream", gated)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            started.set()

    app = api.create_app(base_dir=tmp_path, allow_path_override=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = Server(uvicorn.Config(app, log_level="error", ws="none", lifespan="on"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            assert started.wait(30)
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1/"
            if not qa:
                # Send raw dot segments without the URL normalization done by httpx.
                from http.client import HTTPConnection
                from contextlib import closing
                with closing(HTTPConnection(*sock.getsockname(), timeout=30)) as conn:
                    for token in ("..", "%2e%2e", "CON"):
                        conn.request("GET", "/api/v1/jobs/" + token)
                        reply = conn.getresponse()
                        assert reply.status == 404
                        reply.read()
            method, path = ("POST", "qa") if qa else ("GET", "search/stream?q=test")
            with httpx.Client(base_url=url, trust_env=False, timeout=60) as tc, \
                    tc.stream(method, path, **({"json":{"query":"test"}} if qa else {})) as response:
                assert response.status_code == 200 and "text/event-stream" in response.headers["content-type"]
                frames = (line[6:] for line in response.iter_lines() if line.startswith("data: "))
                assert json.loads(next(frames))["type"] == "thought" and paused.wait(10)
                assert tc.delete("docs/a").json()["generation_id"] == "G2"
                assert tc.get("docs/a").status_code == 404 and not any(offline_answers)
                resume.set()
                events = [json.loads(frame) if frame != "[DONE]" else frame for frame in frames]
                if qa:
                    assert events[-1]["type"] == "done"
                    source = next(e for e in events if e["type"] == "source")
                    assert [d["doc_id"] for d in source["citations"]] == ["a"]
                    assert any(e.get("text") == "offline [doc_fake]" for e in events)
                else:
                    assert events[-1] == "[DONE]"
                    assert any("\x60a\x60 Titlea" in e.get("delta", "") for e in events[:-1])
                    assert {"delta": "offline [doc_fake]"} in events
                prompts, candidates = offline_answers
                assert candidates == [("G1", ["a"])]
                assert len(prompts) == 1 and prompts[0][0] == "G1" and "original-a" in prompts[0][1]
                assert "original-b" not in prompts[0][1]
        finally:
            resume.set()
            server.should_exit = True
            thread.join(30)
            assert not thread.is_alive()


@pytest.mark.parametrize("returns_none", [False, True])
def test_p6a_empty_g1_evidence(tmp_path, monkeypatch, returns_none):
    import api.main as api
    from fastapi.testclient import TestClient
    from api import publish_store as store
    from api.publish_transactions import bootstrap
    from scripts import consistency as audit
    from test_publish_store_and_allocations import legacy, put
    legacy(tmp_path, ["compiled"] * 2)
    (tmp_path / "raw/a.txt").write_bytes(b"  ")
    put(tmp_path / "wiki/a.summary.yaml", dict(doc_id="a", abstract=""))
    put(tmp_path / "wiki/index.yaml", {"documents":[dict(id="a", title="a", abstract_short=""),
                                                  dict(id="b", title="b", abstract_short="short")]})
    put(tmp_path / "meta/relations/knowledge_graph.yaml",
        {"edges":[dict(source="a", target="b", type="same_topic", confidence=1.0)]})
    original = audit._doc_evidence

    def imported(doc, raw):
        if doc["id"] == "a":
            return dict(title="a", full_text_sha256=audit._digest(["", "  "]))
        return original(doc, raw)

    # Emulate an imported G1. Local legacy inventory rejects blanks before bootstrap.
    with monkeypatch.context() as mp:
        mp.setattr(store, "_doc_evidence", imported)
        bootstrap(tmp_path, seed_mode="empty")
    assert store.verify_static(tmp_path)["generation_id"] == "G1"
    if returns_none:
        monkeypatch.setattr(audit, "_doc_evidence", lambda d, *args, **kw:
                            None if d["id"] == "a" else original(d, *args, **kw))
    monkeypatch.setattr(api, "get_llm_client", lambda: object())
    with TestClient(api.create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        frozen = audit._inputs(tmp_path, "offline")
        assert frozen.error == "missing_evidence" and frozen.evidence["a"] is None
        response = tc.post("/api/v1/consistency")
        assert response.status_code == 200
        report = response.json()
        assert report["input_error"] == "missing_evidence"
        assert report["pair_results"][0]["outcome"] == "missing_evidence"
        live = tc.get("/api/v1/consistency")
        assert live.status_code == 200 and live.json()["pair_results"] == []
        assert live.json()["effective_contradictions"] == []


def test_p6a_empty_pair_cannot_match(tmp_path, monkeypatch):
    from scripts import consistency as audit
    live = audit.Inputs([("a", "b")], {"a":None, "b":None}, "input", "missing_evidence")
    monkeypatch.setattr(audit, "_live_inputs", lambda *_: live)
    row = audit._pair("a", "b", live.evidence)
    report = dict(model="offline", publish_confirmed=True, pair_results=[row],
                  effective_pair_verdicts={row["pair_key"]: row})
    result = audit.project_active_report(report, tmp_path)
    assert result["pair_results"] == [] and result["effective_pair_verdicts"] == {}


def test_p6a_consistency_single_projection(library, monkeypatch):
    import api.main as api
    from scripts import consistency as audit
    tc, _, base = library
    calls = []

    def project(report, path):
        calls.append(path)
        return dict(report, effective_contradictions=[{"from": "projection"}])

    monkeypatch.setattr(audit, "project_active_report", project)
    monkeypatch.setattr(api, "extract_effective_contradictions", lambda *_: calls.append("duplicate") or [])
    result = tc.get("/api/v1/consistency")
    assert result.json()["effective_contradictions"] == [{"from": "projection"}]
    assert calls == [base]


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup retry")
def test_p6a_recheck_junction_before_retry(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from api import publish_transactions as tx
    from api.publish_binding import PublishError
    target, outside = tmp_path / "owned", tmp_path / "foreign"
    target.mkdir()
    outside.mkdir()
    (outside / "sentinel").write_bytes(b"keep")
    calls = []
    with ExitStack() as links:
        def redirect(path):
            calls.append(path)
            assert len(calls) == 1
            links.enter_context(_linked_directory(target / "alias", outside))
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error

        monkeypatch.setattr(tx.shutil, "rmtree", redirect)
        with pytest.raises(PublishError, match="unsafe_cleanup"):
            tx._safe_remove(target)
        assert calls == [target] and (outside / "sentinel").read_bytes() == b"keep"
