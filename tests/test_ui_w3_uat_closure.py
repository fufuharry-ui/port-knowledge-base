"""UI-W3. Synthetic transactions, deletion retries and offline workspace events."""
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from api import compile_jobs as jobs, main, workspace_orchestrator as workspace
from api.publish_binding import PublishError
from scripts import doc_admin as admin
from scripts.ontology import merge_ontology_nodes
import test_compile_jobs as transactions
from test_publish_engine_e2e import library
from test_publish_store_and_allocations import put
from test_ui_w1_workspace_and_vector_cache import OVERVIEW, TURN, isolate, local, models


GLOBAL = "meta/ontology/global_ontology.yaml"
KG = "meta/relations/knowledge_graph.yaml"
ENTITY = "meta/ontology/entity_relations.yaml"
PEER = "meta/relations/B.relations.yaml"
INDEX = "wiki/index.yaml"
META = "raw/A.meta.yaml"
ORIGINAL = "originals/a.pdf"
PRIVATE = ["wiki/A.summary.yaml", "meta/ontology/A.ontology.yaml", "meta/relations/A.relations.yaml", "raw/A.txt"]


def read(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", ["merge", "recompile", "absent", "scalar", "yaml", "io", "failed", "fsync"])
def test_commit_ownership(tmp_path, monkeypatch, case):
    doc = transactions.DOC_ID
    transactions.seed_compiled_business_tree(tmp_path)
    path = tmp_path / GLOBAL
    tree = [{"term": "seed", "children": []}]
    prior = ["previous", "obsolete", "", 3]
    if case == "recompile":
        tree.append({"term": "previous"})
    if case in ("recompile", "failed", "fsync"):
        transactions.write_doc_meta(tmp_path, doc, dict(id=doc, status="compiled", ontology_added_terms=prior))
    if case == "absent":
        path.unlink()
        tree = []
    elif case == "yaml":
        path.write_bytes(b"ontology_tree: [")
    elif case != "scalar":
        put(path, dict(ontology_tree=tree))
    before = path.read_bytes() if path.exists() else None
    config = transactions.runtime_config(tmp_path)
    manifest = jobs.prepare_recompile_transaction(doc, tmp_path, config)
    assert admin.bind_doc_compile_job(doc, manifest.job_id, transactions.STARTED_AT,
                                      transactions.DEADLINE, base_dir=tmp_path)
    transactions.transition_manifest(manifest.job_dir, expected=transactions.PREPARED,
                                      target=transactions.SCHEDULED, scheduled_at=transactions.STARTED_AT)
    snapshot = next(a.snapshot for a in manifest.artifacts if a.path == GLOBAL)
    errors = []

    def child():
        transactions.write_valid_compile_outputs(tmp_path, doc)
        merge_ontology_nodes(tree, [dict(term="leaf", parent="middle", grandparent="seed")])
        put(path, dict(ontology_tree=tree))
        if case == "failed":
            (tmp_path / f"wiki/{doc}.summary.yaml").unlink()
        if case == "io":
            read_text = Path.read_text

            def denied(p, *args, **kwargs):
                if p == manifest.job_dir / snapshot:
                    errors.append(p)
                    raise PermissionError("snapshot")
                return read_text(p, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", denied)
        if case == "fsync":
            monkeypatch.setattr(jobs, "_fsync_committed_outputs", Mock(side_effect=OSError("fsync")))

    transactions.install_fake_process(monkeypatch, tmp_path, doc, on_wait=child)
    transition = Mock(wraps=jobs.transition_manifest)
    monkeypatch.setattr(jobs, "transition_manifest", transition)
    readiness = jobs.ServiceReadiness()
    jobs.run_compile_task(manifest.job_id, tmp_path, config, readiness)
    states = [call.kwargs["target"] for call in transition.call_args_list]
    meta = admin.read_doc_meta(doc, tmp_path)
    assert readiness.snapshot()[0] == "ready" and not manifest.job_dir.exists()
    if case in ("failed", "fsync", "io", "yaml"):
        assert transactions.COMMITTED not in states and transactions.ROLLBACKING in states
        assert meta["status"] == "error"
        assert path.read_bytes() == before
        assert meta.get("ontology_added_terms") == (prior if case in ("failed", "fsync") else None)
        if case == "io":
            assert errors
    else:
        assert states[-1] == transactions.COMMITTED and meta["status"] == "compiled"
        if case == "scalar":
            assert "ontology_added_terms" not in meta
        else:
            expected = ["leaf", "middle"] + (["previous"] if case == "recompile" else [])
            assert meta["ontology_added_terms"] == expected


def test_yaml_contracts(tmp_path):
    path = tmp_path / "tree.yaml"
    assert admin._load_yaml_strict(path) == (False, None)
    with pytest.raises(FileNotFoundError):
        jobs._extract_valid_ontology_terms(path)
    path.write_bytes(b"")
    assert admin._load_yaml_strict(path) == (True, {})
    assert jobs._extract_valid_ontology_terms(path) is None
    path.write_bytes(b"ontology_tree: &x [{term: a, children: *x}, {term: ' '}, {term: 1}]")
    assert jobs._extract_valid_ontology_terms(path) == {"a"}
    path.write_bytes(b"[")
    for fn in (admin._load_yaml_strict, jobs._extract_valid_ontology_terms):
        with pytest.raises(yaml.YAMLError):
            fn(path)


@pytest.fixture
def site(project_dir):
    base = project_dir
    for rel in PRIVATE:
        put(base / rel, {"doc_id": "A"})
    (base / ORIGINAL).write_bytes(b"original")
    put(base / META, dict(id="A", source_original="originals\\a.pdf",
                          file_hash="sha256:" + hashlib.sha256(b"original").hexdigest(),
                          ontology_added_terms=["leaf", "parent", "shared"]))
    put(base / INDEX, dict(documents=[dict(id="A"), dict(id="B", ontology_terms=["shared"])]))
    put(base / KG, dict(edges=[dict(source="A", target="B"), dict(source="B", target="A"),
                              dict(source="B", target="C", doc_id="A")]))
    put(base / ENTITY, dict(edges=[dict(source="leaf", target="parent", doc_id="A"),
                                  dict(source="A", target="C", doc_id="B"),
                                  dict(source="B", target="A")]))
    put(base / PEER, dict(doc_id="B", relations=[dict(target_doc_id="A"), dict(target_doc_id="C")]))
    put(base / GLOBAL, dict(total_nodes=99, last_updated="old", ontology_tree=[
        dict(term="seed", children=[
            dict(term="parent", parent="seed", definition="keep", children=[dict(term="leaf", parent="parent")]),
            dict(term="shared", parent="seed")])]))
    return base


def test_owned_deletion(site):
    result = admin.remove_doc("A", site)
    assert result["removed"] and result["cleaned_refs"]["ontology_nodes_removed"] == 2
    assert all(not (site / rel).exists() for rel in [*PRIVATE, META, ORIGINAL])
    assert read(site / KG)["edges"] == [dict(source="B", target="C", doc_id="A")]
    assert read(site / ENTITY)["edges"] == [dict(source="A", target="C", doc_id="B"), dict(source="B", target="A")]
    assert read(site / PEER) == dict(doc_id="B", relations=[dict(target_doc_id="C")])
    assert read(site / INDEX)["documents"] == [dict(id="B", ontology_terms=["shared"])]
    tree = read(site / GLOBAL)
    assert tree["total_nodes"] == 2 and tree["last_updated"] != "old"
    assert tree["ontology_tree"] == [dict(term="seed", children=[dict(term="shared", parent="seed")])]
    assert admin.remove_doc("A", site) == dict(doc_id="A", removed=False, reason="not found")


@pytest.mark.parametrize("case", [
    "mismatch", "no_prefix", "missing_hash", "missing_source", "wrong_owner", "traversal",
    "shared", "bad_peer", "hardlink", "symlink", "directory_link", "changed", "replaced",
])
def test_preserve_original(site, case, monkeypatch):
    path = site / ORIGINAL
    meta = read(site / META)
    if case == "mismatch":
        meta["file_hash"] = "sha256:" + "f" * 64
    elif case == "no_prefix":
        meta["file_hash"] = meta["file_hash"][7:]
    elif case == "missing_hash":
        del meta["file_hash"]
    elif case == "missing_source":
        del meta["source_original"]
    elif case == "wrong_owner":
        meta["id"] = "B"
    elif case == "traversal":
        meta["source_original"] = "originals/../originals/a.pdf"
    elif case == "shared":
        put(site / "raw/B.meta.yaml", dict(id="B", source_original="originals/./a.pdf"))
    elif case == "bad_peer":
        (site / "raw/B.meta.yaml").write_bytes(b"[")
    elif case == "hardlink":
        (site / "other").hardlink_to(path)
    elif case in ("symlink", "directory_link"):
        link = path if case == "symlink" else path.parent
        target = site / "outside_originals"
        link.rename(target)
        try:
            link.symlink_to(target, target_is_directory=case == "directory_link")
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink unavailable: {exc}")
    else:
        unlink = Path.unlink

        def replace(p, *args, **kwargs):
            if p == site / PRIVATE[-1]:
                if case == "replaced":
                    new = site / "replacement"
                    new.write_bytes(path.read_bytes())
                    new.replace(path)
                else:
                    path.write_bytes(b"changed")
            return unlink(p, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", replace)
    put(site / META, meta)
    refs = admin.remove_doc("A", site)["cleaned_refs"]
    assert path.read_bytes() == (b"changed" if case == "changed" else b"original")
    assert refs["original_preserved_reason"]
    if case in ("changed", "replaced"):
        assert refs["original_preserved_reason"] == "changed_before_unlink"


@pytest.mark.parametrize("key", ["term", "parent", "grandparent", "source", "target", "index"])
def test_protected_descendant_keeps_definition_and_chain(site, key):
    if key == "index":
        put(site / INDEX, dict(documents=[dict(id="A"), dict(id="B", ontology_terms=["leaf"])]))
    elif key in ("source", "target"):
        put(site / ENTITY, dict(edges=[{"doc_id": "B", key: "leaf"}]))
    else:
        put(site / "meta/ontology/B.ontology.yaml", dict(ontology_nodes=[{key: "leaf"}]))
    before = read(site / GLOBAL)["ontology_tree"][0]["children"][0]
    admin.remove_doc("A", site)
    assert read(site / GLOBAL)["ontology_tree"][0]["children"][0] == before


@pytest.mark.parametrize("broken", [b"[", b"42"])
def test_bad_peer_ontology_disables_pruning(site, broken):
    (site / "meta/ontology/B.ontology.yaml").write_bytes(broken)
    before = (site / GLOBAL).read_bytes()
    refs = admin.remove_doc("A", site)["cleaned_refs"]
    assert refs["ontology_prune_skipped"] == "peer_ontology_unreadable"
    assert (site / GLOBAL).read_bytes() == before


@pytest.mark.parametrize("terms", [None, [], "leaf", ["leaf", None], ["leaf", " "]])
def test_no_pruning_without_proof(site, terms):
    meta = read(site / META)
    meta["ontology_added_terms"] = terms
    put(site / META, meta)
    before = (site / GLOBAL).read_bytes()
    assert admin.remove_doc("A", site)["removed"]
    assert (site / GLOBAL).read_bytes() == before


def test_shared_term_ownership_does_not_transfer(site):
    put(site / "raw/B.meta.yaml", dict(id="B", ontology_added_terms=[]))
    put(site / "meta/ontology/B.ontology.yaml", dict(ontology_nodes=[dict(term="shared")]))
    for doc in "AB":
        assert admin.remove_doc(doc, site)["removed"]
        assert jobs._extract_valid_ontology_terms(site / GLOBAL) == {"seed", "shared"}


def business_files(base):
    return {p: p.read_bytes() for folder in ("raw", "wiki", "meta", "originals")
            for p in (base / folder).rglob("*") if p.is_file()}


@pytest.mark.parametrize("doc", ["", " ", "a/b", "a\\b", "a..b", "a\nb", "a\x7fb", "x:y"])
def test_unsafe_id(site, doc):
    before = business_files(site)
    with pytest.raises(ValueError):
        admin.remove_doc(doc, site)
    assert business_files(site) == before


@pytest.mark.parametrize("path,content", [
    (PEER, "doc_id: ' '\nrelations: []"), (PEER, "doc_id: B\nrelations: [{}]"),
    (PEER, "doc_id: C\nrelations: []"), (PEER, "doc_id: B"), (PEER, "["),
    (PEER, "doc_id: B\nrelations: {}"), (PEER, "[]"), (PEER, "doc_id: B\nrelations: [0]"),
    (PEER, "doc_id: B\nrelations: [{target_doc_id: '  '}]"),
    ("meta/relations/ B.relations.yaml", "doc_id: ' B'\nrelations: []"),
    (INDEX, "[]"), (INDEX, "documents: {}"), (META, "42"), (KG, "[]"), (ENTITY, "[]"),
    (GLOBAL, "ontology_tree: {}"), (GLOBAL, "ontology_tree: &x [{term: leaf, children: *x}]"),
])
def test_preflight_blocks_before_mutation(site, path, content, monkeypatch):
    (site / path).write_text(content, encoding="utf-8")
    before = business_files(site)
    monkeypatch.setattr(admin, "_atomic_yaml_dump", Mock(side_effect=AssertionError("early write")))
    with pytest.raises(ValueError):
        admin.remove_doc("A", site)
    assert before == business_files(site)


@pytest.mark.parametrize("has_meta,fail_at", [
    (has_meta, rel) for has_meta in (True, False)
    for rel in [KG, ENTITY, PEER, GLOBAL, *PRIVATE, ORIGINAL, INDEX, META]
    if has_meta or rel not in (GLOBAL, ORIGINAL, META)
])
def test_failure_then_idempotent_retry(site, monkeypatch, has_meta, fail_at):
    if not has_meta:
        (site / META).unlink()
    sequence = [KG, ENTITY, PEER, GLOBAL, *PRIVATE, ORIGINAL, INDEX, META]
    if not has_meta:
        sequence = [rel for rel in sequence if rel not in (GLOBAL, ORIGINAL, META)]
    calls = []
    dump, unlink = admin._atomic_yaml_dump, Path.unlink

    def inject(path):
        for rel in sequence:
            if site / rel == path:
                calls.append(rel)
                if rel == fail_at:
                    raise PermissionError("simulated")
                break

    def write(path, data):
        inject(path)
        dump(path, data)

    def delete(path, *args, **kwargs):
        inject(path)
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(admin, "_atomic_yaml_dump", write)
        patch.setattr(Path, "unlink", delete)
        with pytest.raises(PermissionError, match="simulated"):
            admin.remove_doc("A", site)
    assert calls == sequence[:sequence.index(fail_at) + 1]
    assert (site / META).exists() or read(site / INDEX)["documents"][0]["id"] == "A"
    assert admin.remove_doc("A", site)["removed"]
    assert all(not (site / p).exists() for p in [*PRIVATE, META])
    assert (site / ORIGINAL).exists() == (not has_meta)
    assert [d["id"] for d in read(site / INDEX)["documents"]] == ["B"]
    assert read(site / PEER)["relations"] == [dict(target_doc_id="C")]
    assert not admin.remove_doc("A", site)["removed"]


def test_v1_counts_include_documents_outside_recent(local, monkeypatch):
    statuses = ["compiled", "raw", "legacy_raw", "compiling", "error", "unknown", "compiled", "legacy_error"]
    rows = [dict(id=str(i), status=status) for i, status in enumerate(statuses)]
    monkeypatch.setattr(main, "_load_document_catalog", lambda: rows)
    monkeypatch.setattr(main, "_load_index", lambda: dict(documents=rows[:1]))
    data = local.get(OVERVIEW).json()
    assert data["library_mode"] == "v1" and len(data["recent_docs"]) == 6
    assert data["total_docs"] == 8 and data["searchable_doc_count"] == 1
    assert data["status_counts"] == dict(compiled=2, pending=3, error=2)


def test_v2_counts(library):
    client, _, _ = library
    data = client.get(OVERVIEW).json()
    assert data["library_mode"] == "v2_active" and data["total_docs"] == 3
    assert data["searchable_doc_count"] == 1
    assert data["status_counts"] == dict(compiled=1, pending=1, error=1)


def stream(client, query="普通提问", *, header="1", **context):
    headers = {"X-Workspace-Progress": header} if header else {}
    response = client.post(TURN, headers=headers, json=dict(query=query, context=context))
    assert response.status_code == 200
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


@pytest.mark.parametrize("mode,level", [("qa", "L1"), ("compare", "L2")])
def test_negotiated_progress(local, models, mode, level):
    rows = stream(local, mode_hint=mode)
    assert [r["type"] for r in rows[:5]] == ["meta", "thought", "thought", "route", "thought"]
    assert rows[3]["level"] == level and rows[-1] == dict(type="done", completed=True)
    assert [row["step"] for row in rows if row["type"] == "thought"] == [1, 2, 3]
    assert rows[1]["message"] == "正在检索候选文档…"
    assert rows[2]["message"] == "已初筛 3 篇候选文档，正在评估相关性…"
    assert rows[4]["message"] == f"已核对 {len(rows[-2]['sources'])} 篇正文，正在生成回答"


@pytest.mark.parametrize("header", [None, "0", "true"])
def test_default_worker_protocol(local, models, monkeypatch, header):
    original = workspace._turn_events
    calls = []

    def legacy(*args):
        calls.append(len(args))
        return original(*args)

    monkeypatch.setattr(workspace, "_turn_events", legacy)
    rows = stream(local, header=header)
    assert calls == [5] and rows[1]["type"] == "route"
    assert [r["step"] for r in rows if r["type"] == "thought"] == [1]
    assert rows[-1]["completed"]


@pytest.mark.parametrize("query,context,expected", [
    ("稽核状态", {}, []), ("总结正文", {"doc_id": "A"}, [1]),
    ("比较", {"compare_doc_ids": ["A", "B"]}, [1]),
    ("比较", {"compare_doc_ids": ["missing"]}, []),
])
def test_direct_and_explicit_skip_selection(local, models, query, context, expected):
    rows = stream(local, query, **context)
    assert rows[1]["type"] == "route" and rows[-1]["completed"]
    assert [r["step"] for r in rows if r["type"] == "thought"] == expected
    assert not models[0].called and not models[1].called


def test_auto_compare_no_candidates(local, models):
    models[0].side_effect = lambda *a, **kw: []
    rows = stream(local, "横向比较两篇方案")
    assert [r["type"] for r in rows] == ["meta", "thought", "route", "source", "done"]
    assert rows[1]["step"] == 1 and rows[2]["level"] == "L2"
    assert rows[3]["evidence_status"] == "no_candidates" and rows[4]["completed"]
    assert not models[1].called and not models[2].called


@pytest.mark.parametrize("quota", [True, False])
def test_layer2_failure_contract(local, models, monkeypatch, quota):
    fallback = Mock(side_effect=lambda candidates, *a, **kw: candidates[:1])
    monkeypatch.setattr(workspace.search, "select_layer2_fallback", fallback)
    error = RuntimeError("layer2")
    if quota:
        error.status_code = 402
    models[1].side_effect = error
    rows = stream(local)
    assert [r["step"] for r in rows if r["type"] == "thought"] == ([1, 2] if quota else [1, 2, 3])
    assert rows[-1] == dict(type="done", completed=not quota)
    assert fallback.called == (not quota)
    assert rows[-2]["type"] == ("error" if quota else "source")


@pytest.mark.parametrize("corrupt", [False, True])
def test_cancellation_and_snapshot_gate(library, monkeypatch, corrupt):
    client, _, _ = library
    failure = Mock(wraps=main._stream_failure)
    monkeypatch.setattr(main, "_stream_failure", failure)

    def stop(*args, cancel_event, **kwargs):
        if corrupt:
            raise PublishError("snapshot_corrupt")
        cancel_event.set()
        raise workspace.WorkspaceCancelled()

    monkeypatch.setattr(main, "layer1_filter", stop)
    rows = stream(client)
    assert rows[0]["type"] == "meta"
    assert all(row["step"] == 1 for row in rows if row["type"] == "thought")
    assert failure.called == corrupt
    if corrupt:
        assert [row["type"] for row in rows] == ["meta", "thought", "error", "done"]
        assert not rows[-1]["completed"]
    else:
        assert all(row["type"] in ("meta", "thought") for row in rows)
    assert client.get("/api/v1/ready").status_code == (503 if corrupt else 200)
