"""RF-03D. Synthetic libraries only, with real publication, rollback and replay."""
import builtins
from contextlib import contextmanager
from hashlib import sha256
import io
from itertools import permutations
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from api import publish_engine as engine, publish_store as store, publish_transactions as tx
from api.publish_binding import PublishError, read
from api.publish_reader import PublishedSnapshotReader
from api.runtime_guard import load_compile_runtime_config, txn_lock_path
from scripts import compile as compiler, publish_admin as admin, relate, search
from test_app_v2_closure import old_client
from test_publish_bootstrap_and_recovery import resume, crash_after, Crash
from test_publish_engine_e2e import install_offline_compiler
from test_publish_new_version_and_dual_state import API, client, post, version
from test_publish_store_and_allocations import legacy, put


EMPTY = {"ontology_tree": []}
GLOBAL = "meta/ontology/global_ontology.yaml"
DOC = "meta/ontology/a.ontology.yaml"
INDEX = "wiki/index.yaml"
SUMMARY = "wiki/a.summary.yaml"


def node(name, parent=None, definition="", **extra):
    return dict(term=name, parent=parent, definition=definition, **extra)


def extract(base, doc, rows):
    put(base / f"meta/ontology/{doc}.ontology.yaml", dict(doc_id=doc, ontology_nodes=rows))


def tree(base):
    return PublishedSnapshotReader(base).load().ontology


def derived(base, doc):
    row = PublishedSnapshotReader(base).load().documents[doc]
    return read(base / store.PUB / "derived" / doc / row["doc_version_id"] /
                row["compile_id"] / "ontology.yaml")


def offline(base, monkeypatch, rows):
    install_offline_compiler(base, monkeypatch)
    put(base / "answer.yaml", dict(ontology_nodes=rows))
    (base / "openai.py").write_text("""
from types import SimpleNamespace as NS
import json, os, yaml
from pathlib import Path

class OpenAI:
    def __init__(self, **kw):
        self.chat = NS(completions=self)

    def create(self, **kw):
        prompt = kw['messages'][1]['content']
        if '"ontology_nodes"' in prompt:
            stage = "B"
            data = yaml.safe_load(Path("answer.yaml").read_bytes())
        elif '"key_points"' in prompt and '"abstract"' in prompt:
            stage = "A"
            data = dict(abstract="offline", key_points=[], sections=[dict(title="Overview")])
        else:
            stage = "D"
            data = dict(relations=[])
        with open("calls.jsonl", "a", encoding="utf8") as stream:
            print(json.dumps([stage, kw.get("extra_body"), os.environ.get("COMPILE_UNRELATED"),
                              prompt]), file=stream)
        return NS(choices=[NS(message=NS(content=json.dumps(data)))])
""", encoding="utf8")


def calls(base):
    return [json.loads(line) for line in (base / "calls.jsonl").read_text(encoding="utf8").splitlines()]


def receipt(tc, response, state="COMMITTED"):
    assert response.status_code == 200, response.text
    job = tc.get(API + "jobs/" + response.json()["job_id"]).json()
    assert job["state"] == state, job
    return job


def recompile(tc):
    return receipt(tc, tc.post(API + "docs/a/recompile"))


def remove(tc, doc):
    return receipt(tc, tc.delete(API + "docs/" + doc))


@pytest.fixture
def normalize(monkeypatch):
    monkeypatch.setitem(sys._xoptions, "pkb_v2", True)

    def run(rows, existing=None, previous=None):
        return compiler._normalize_v2_ontology_nodes({"ontology_nodes": rows}, existing or {}, previous)
    return run


@pytest.mark.parametrize("rows,ordered,terms", [
    ([node("z", "p"), node("a", "p", grandparent="g")],
     [node("g"), node("p", "g"), node("a", "p"), node("z", "p")], ["a", "z"]),
    ([node("x", "p"), node("x", "p", "X", grandparent="g")],
     [node("g"), node("p", "g"), node("x", "p", "X")], ["x"]),
    ([node("x", "p", grandparent="z"), node("y", "p", grandparent="b")],
     [node("b"), node("p", "b"), node("x", "p"), node("y", "p")], ["x", "y"]),
    ([node("a", "b"), node("b", "a")], [node("a"), node("b", "a")], ["a", "b"]),
    ([node("b", "c"), node("c", "a"), node("a", "b")],
     [node("a"), node("c", "a"), node("b", "c")], ["a", "b", "c"]),
    ([node("x", "x", grandparent="y"), node("b", "a", grandparent="b"), node("c", "none")],
     [node("a"), node("c"), node("x"), node("b", "a")], ["b", "c", "x"]),
])
def test_order_independent_normalization(normalize, rows, ordered, terms):
    for order in permutations(rows):
        assert normalize(list(order)) == (ordered, terms)


@pytest.mark.parametrize("bad", [None, [], {}, {"ontology_nodes": None}, {"ontology_nodes": {}},
    *[dict(ontology_nodes=[x]) for x in (None, {}, node(1), node(" "), node("a", False),
        node("a", grandparent=0), node("a", definition={}), node("a", children=[{}]),
        node("a", children=None), node("a", children=""), node("a", children={}))]])
def test_model_output_is_strict(normalize, bad):
    with pytest.raises(compiler.OntologyValidationError, match="invalid_ontology"):
        compiler._normalize_v2_ontology_nodes(bad, {})


def test_conflicts_precede_alignment_and_external_ancestors_are_never_emitted(normalize):
    existing = {"p": node("p", "g", "X"), "g": node("g", "r"), "r": node("r")}
    assert normalize([]) == ([], [])
    assert normalize([node("a", "p", grandparent="wrong")], existing) == ([node("a", "p")], ["a"])
    assert normalize([node("a", "new", grandparent="g")], existing) == (
        [node("new", "g"), node("a", "new")], ["a"])
    assert normalize([node("x", "null", None, children=[])]) == ([node("x")], ["x"])
    for previous in (None, {"p": node("p", "g")}, {"p": node("p", "other", "X")}):
        assert normalize([node("p", "g", "X")], existing, previous) == ([node("p", "g")], ["p"])
    for change in (dict(parent="r"), dict(definition="Y"), dict(grandparent="z")):
        first = node("p", "g", "X", grandparent="r")
        for order in permutations([first, {**first, **change}]):
            with pytest.raises(compiler.OntologyValidationError):
                normalize(list(order), existing, existing)


@pytest.mark.parametrize("rows,expected", [
    ([node("leaf", "p", grandparent="root")], ["root", "p", "leaf"]),
    ([node("root")], ["root"]),
    ([node("y"), node("x")], ["x", "y"]),
])
def test_empty_seed_upload_g2_and_idempotent_recompile(tmp_path, monkeypatch, rows, expected):
    offline(tmp_path, monkeypatch, rows)
    put(tmp_path / "answer.yaml", dict(ontology_nodes=rows, doc_id="forged", extracted_at="forged",
                                      _explicit_terms=["forged"], extra="ignore"))
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        job = receipt(tc, post(tc, "upload", b"new document"))
        assert job["generation_id"] == "G2"
        doc = job["doc_id"]
        obj = derived(tmp_path, doc)
        assert set(obj) == {"doc_id", "extracted_at", "ontology_nodes"}
        assert obj["doc_id"] == doc and obj["extracted_at"] != "forged"
        assert [n["term"] for n in obj["ontology_nodes"]] == expected
        assert all(set(n) == {"parent", "term", "definition"} for n in obj["ontology_nodes"])
        snap = PublishedSnapshotReader(tmp_path).load()
        assert snap.index["documents"][0]["ontology_terms"] == sorted(n["term"] for n in rows)
        assert snap.ontology["total_nodes"] == len(expected)
        receipt(tc, tc.post(API + f"docs/{doc}/recompile"))
        assert derived(tmp_path, doc)["ontology_nodes"] == obj["ontology_nodes"]
        assert tree(tmp_path) == snap.ontology
    assert "直接父类（若为顶级分类可填 null）" in calls(tmp_path)[1][-1]
    assert "直接父类（必填）" in compiler.ONTOLOGY_SCHEMA


@pytest.mark.parametrize("owner", [True, False])
def test_coownership_after_recompile_removal_and_restart(tmp_path, monkeypatch, owner):
    base = legacy(tmp_path, ["compiled"] * 2)
    shared = node("shared", definition="X")
    if owner:
        extract(base, "a", [shared])
    extract(base, "b", [shared])
    offline(base, monkeypatch, [shared])
    tx.bootstrap(base, seed_mode="empty")
    # Empty historical reference is introduced by a real first recompile.
    with client(base) as tc:
        if not owner:
            recompile(tc)
            assert derived(base, "a")["ontology_nodes"] == [node("shared")]
        recompile(tc)
        expected = "X" if owner else ""
        assert derived(base, "a")["ontology_nodes"] == [node("shared", definition=expected)]
        assert not list((base / store.PUB).rglob("_prev_self.yaml"))
        remove(tc, "b")
        assert tree(base)["ontology_tree"][0]["definition"] == expected
        digest = sha256(store.encode(tree(base))).digest()
    assert resume(base) == "v2_active"
    assert sha256(store.encode(tree(base))).digest() == digest
    with client(base) as tc:
        put(base / "answer.yaml", dict(ontology_nodes=[node("shared", "new", "Y")]))
        version(tc, "a", b"corrected")
        assert derived(base, "a")["ontology_nodes"] == [node("new"), node("shared", "new", "Y")]


def test_changed_coowner_and_new_upload_only_reference_existing_definition(tmp_path, monkeypatch):
    base = legacy(tmp_path, ["compiled"] * 2)
    for doc in "ab":
        extract(base, doc, [node("s", definition="X")])
    offline(base, monkeypatch, [node("s", "wrong", "Y")])
    tx.bootstrap(base, seed_mode="empty")
    with client(base) as tc:
        version(tc, "a", b"changed")
        assert derived(base, "a")["ontology_nodes"] == [node("s")]
        put(base / "answer.yaml", dict(ontology_nodes=[node("s", definition="X")]))
        doc = receipt(tc, post(tc, "upload", b"third"))["doc_id"]
        assert derived(base, doc)["ontology_nodes"] == [node("s")]
        assert tree(base)["ontology_tree"][0]["definition"] == "X"
        remove(tc, "b")
        assert tree(base)["ontology_tree"][0]["definition"] == ""


def test_synthetic_parent_upgrade_and_fallback(tmp_path, monkeypatch):
    offline(tmp_path, monkeypatch, [node("leaf", "root")])
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        receipt(tc, post(tc, "upload", b"leaf"))
        put(tmp_path / "answer.yaml", dict(ontology_nodes=[node("root", definition="X")]))
        doc = receipt(tc, post(tc, "upload", b"root"))["doc_id"]
        assert tree(tmp_path)["ontology_tree"][0]["definition"] == "X"
        remove(tc, doc)
        assert tree(tmp_path)["ontology_tree"][0]["definition"] == ""


def test_storage_never_repairs_unowned_structure_or_conflicting_direct_injection():
    rebuild = store._rebuild_ontology_from_sources
    for nodes, code in [
        ([node("a", "missing")], "dangling_parent"),
        ([node("p"), node("p", "q")], "conflicting_term"),
        ([node("p", None, "a"), node("p", None, "b")], "conflicting_term"),
        ([node("p"), node("a", "p", grandparent="g")], "grandparent_conflict"),
    ]:
        with pytest.raises(PublishError, match=code):
            rebuild(EMPTY, [("a", nodes)], EMPTY, strict_sources={"a"})
    for order in permutations([node("p"), node("p", definition="X")]):
        assert rebuild(EMPTY, [("a", list(order))], EMPTY)["ontology_tree"][0]["definition"] == "X"
    cycle = node("loop")
    cycle["children"] = [cycle]
    for seed, previous in ((dict(ontology_tree=[cycle]), EMPTY), (EMPTY, dict(ontology_tree=[cycle]))):
        with pytest.raises(PublishError, match="invalid_ontology"):
            rebuild(seed, [], previous)


@pytest.mark.parametrize("bad", [dict(parent=False), *(dict(children=x) for x in
                         ({}, "", set(), b"", None, False, 0))])
def test_new_storage_and_migration_are_strict(tmp_path, bad):
    rows = [{**node("a"), **bad}]
    with pytest.raises(PublishError, match="invalid_ontology"):
        store._rebuild_ontology_from_sources(EMPTY, [("a", rows)], EMPTY, strict_sources={"a"})
    legacy(tmp_path, ["compiled"])
    extract(tmp_path, "a", rows)
    for fn in (store.diagnose_legacy_ontology, store.extract_legacy_seed):
        with pytest.raises(PublishError, match="invalid_ontology"):
            fn(tmp_path)


def test_historical_falsy_fields_replay_audit_continue_and_reaudit(tmp_path, monkeypatch):
    base = legacy(tmp_path, ["compiled", "compiled"])
    rows = [node(t) for t in "wxyz"]
    offline(base, monkeypatch, rows)
    tx.bootstrap(base, seed_mode="empty")
    with client(base) as tc:
        job = recompile(tc)
    # Recreate a digest-consistent pre-upgrade G2. No bypass of the reader or recovery.
    root = base / store.PUB
    path = root / "derived/a/V1/C2/ontology.yaml"
    put(path, dict(doc_id="a", ontology_nodes=[node(t, False, children=value)
        for t, value in zip("wxyz", ({}, "", set(), b""))]))
    generation = root / "generations/G2/generation.yaml"
    gen = read(generation)
    gen["objects"]["derived/a/V1/C2"]["ontology.yaml"] = store.sha(path.read_bytes())
    put(generation, gen)
    history = store.history_rows(root)
    history[-1]["generation_sha256"] = store.sha(generation.read_bytes())
    put(root / "applied_history.yaml", history)
    put(root / "current.yaml", history[-1])
    put(base / store.RECEIPTS / "terminal" / (job["job_id"] + ".yaml"), history[-1])
    assert resume(base) == "v2_active"
    for gen in ("G2", "G3"):
        report = store.audit_v2_ontology_history(base)
        assert report["generation_id"] == gen
        for key in ("legacy_falsy_parent", "legacy_nonlist_empty_children"):
            assert report[key + "_count"] == 4
            assert report[key + "_artifacts"] == ["derived/a/V1/C2/ontology.yaml"]
        if gen == "G2":
            with client(base) as tc:
                assert recompile(tc)["generation_id"] == "G3"
    assert tree(base)["total_nodes"] == 4


def assert_searchable(base):
    snap = PublishedSnapshotReader(base).load()
    with patch.object(search, "VectorEngine", side_effect=RuntimeError("offline")):
        assert search.layer1_filter("short", snap.index, ontology=snap.ontology)[0]["id"] == "a"


BAD_FIELDS = [
    (INDEX, {"ontology_terms": [1]}), (INDEX, {"abstract_short": None}), (INDEX, {"text": None}),
    (INDEX, {"abstract": [1]}), (INDEX, {"abstract_short": "", "abstract": {"a": 1}}),
    (INDEX, {"title": b"A"}), (INDEX, {"title": {"bad": 1}}), (INDEX, {"title": 3}),
    (INDEX, {"title": []}), (SUMMARY, {"sections": [{}]}), (SUMMARY, {"sections": "bad"}),
    (SUMMARY, {"sections": [{"title": 123}]}), (SUMMARY, {"sections": [None]}),
    (SUMMARY, {"sections": [{"title": "t", "page_range": 1}]}),
]


def inject(base, path, fields):
    obj = read(base / path)
    value = obj["documents"][0] if Path(path).name == "index.yaml" else obj
    if "abstract" in fields:
        value.pop("abstract_short", None)
    value.update(fields)
    put(base / path, obj)


@pytest.mark.parametrize("path,fields", BAD_FIELDS)
def test_invalid_search_fields_block_sandbox_migration_and_audit(tmp_path, monkeypatch, capsys, path, fields):
    code = "invalid_index" if path == INDEX else "invalid_summary"
    base = legacy(tmp_path, ["compiled"])
    inject(base, path, fields)
    with pytest.raises(PublishError, match=code):
        store.extract_legacy_seed(base)
    if path == SUMMARY:
        assert store.diagnose_legacy_ontology(base)["local_markers_v1"]
    else:
        with pytest.raises(PublishError, match=code):
            store.diagnose_legacy_ontology(base)
    # The legacy identity builder consumes abstract before bootstrap can finish.
    # Construct a consistent historical index independently of that writer.
    if "abstract" in fields:
        put(base / INDEX, dict(documents=[dict(id="a", abstract_short="short")]))
    tx.bootstrap(base, seed_mode="empty")
    if "abstract" in fields:
        root = base / store.PUB
        folder = root / "generations/G1"
        inject(folder, "index.yaml", fields)
        assert read(folder / "index.yaml")["documents"] == [{"id": "a", **fields}]
        gen = read(folder / "generation.yaml")
        gen["files"]["index.yaml"] = store.sha((folder / "index.yaml").read_bytes())
        put(folder / "generation.yaml", gen)
        row = read(root / "current.yaml")
        row["generation_sha256"] = store.sha((folder / "generation.yaml").read_bytes())
        put(root / "current.yaml", row)
        put(root / "applied_history.yaml", [row])
        put(base / store.RECEIPTS / "terminal" / (row["job_id"] + ".yaml"), row)
    assert cli(capsys, base, "check-v2-compat", exit_code=1) == dict(status="blocked", code=code)

    clean = base / "clean"
    clean.mkdir()
    legacy(clean, ["compiled"])
    tx.bootstrap(clean, seed_mode="empty")
    original = engine.build_generation
    observed = []

    def inject_compile(base, cfg, folder, m):
        sandbox = folder / "sandbox"
        put(sandbox / "raw/a.meta.yaml", dict(status="compiled"))
        put(sandbox / SUMMARY, dict(doc_id="a", abstract="new"))
        extract(sandbox, "a", [])
        put(sandbox / "meta/relations/a.relations.yaml", dict(doc_id="a", relations=[]))
        inject(sandbox, path, fields)
        return m

    def build(*args):
        try:
            return original(*args)
        except PublishError as exc:
            observed.append(str(exc))
            raise

    monkeypatch.setattr(engine, "_compile", inject_compile)
    monkeypatch.setattr(engine, "build_generation", build)
    with client(clean) as tc:
        job = receipt(tc, tc.post(API + "docs/a/recompile"), "ROLLED_BACK")
        assert observed == [code] and job["error_code"] == "compile_failed"
        assert tc.get(API + "ready").status_code == 200
        assert store.verify_static(clean)["generation_id"] == "G1"
        assert_searchable(clean)


@pytest.mark.parametrize("title", [None, "missing"])
def test_valid_optional_search_fields(tmp_path, title):
    base = legacy(tmp_path, ["compiled"])
    item = dict(id="a", abstract="short", ontology_terms=["ok"], text="ok")
    if title is None:
        item["title"] = None
    put(base / INDEX, dict(documents=[item]))
    inject(base, SUMMARY, {"sections": [dict(title="ok", page_range="1-2"), dict(title="", page_range=None)]})
    store.extract_legacy_seed(base)
    tx.bootstrap(base, seed_mode="empty")
    assert store.audit_v2_ontology_history(base)["status"] == "ok"


@pytest.mark.parametrize("kind", ["upload", "new_version", "recompile"])
def test_step_b_stops_before_index_and_relations_and_rollback_survives_restart(tmp_path, monkeypatch, kind):
    base = legacy(tmp_path, ["compiled"] * 2)
    offline(base, monkeypatch, [node("x", False)])
    tx.bootstrap(base, seed_mode="empty")
    original = tx._rollback
    errors = []

    def observe(base, cfg, folder, m, code):
        sandbox = folder / "sandbox"
        errors.append((code, read(sandbox / f"raw/{m.doc_id}.meta.yaml"),
                       read(sandbox / INDEX), (sandbox / f"meta/relations/{m.doc_id}.relations.yaml").exists()))
        return original(base, cfg, folder, m, code)

    monkeypatch.setattr(tx, "_rollback", observe)
    with client(base) as tc:
        index = PublishedSnapshotReader(base).load().index
        response = (tc.post(API + "docs/a/recompile") if kind == "recompile" else
                    post(tc, "upload" if kind == "upload" else "docs/a/versions", b"fresh"))
        job = receipt(tc, response, "ROLLED_BACK")
        assert [c[0] for c in calls(base)] == ["A", "B"]
        (code, meta, actual, relation), = errors
        assert meta["status"] == "error" and actual == index and not relation
        assert code == meta["error_code"] == job["error_code"] == "invalid_ontology"
        assert tc.get(API + "ready").status_code == 200
    with client(base) as tc:
        assert tc.get(API + "jobs/" + job["job_id"]).json() == job
        assert store.verify_static(base, strict_accepted=True)["generation_id"] == "G1"


def test_sandbox_never_inherits_stale_errors_or_modifies_upload(tmp_path, monkeypatch):
    base = legacy(tmp_path, ["compiled"])
    meta = dict(read(base / "raw/a.meta.yaml"), error_code="invalid_ontology", error_message="old")
    put(base / "raw/a.meta.yaml", meta)
    tx.bootstrap(base, seed_mode="empty")
    snap = PublishedSnapshotReader(base).load()
    payload = {"raw.txt": b"new", "meta.yaml": store.encode(meta)}
    for kind in ("recompile", "new_version", "upload"):
        folder = base / kind
        m = SimpleNamespace(kind=kind, doc_id="a")
        engine.materialize(folder, snap, m, None if kind == "recompile" else payload)
        sandbox = folder / "sandbox"
        path = sandbox / "raw/a.meta.yaml"
        assert not {"error_code", "error_message"} & read(path).keys()
        assert (sandbox / "meta/ontology/_prev_self.yaml").exists() == (kind != "upload")
        put(path, meta)
        monkeypatch.setattr(compiler, "RAW_DIR", path.parent)
        monkeypatch.setattr(compiler, "BASE_DIR", sandbox)
        compiler._update_meta_status("a", "error", "unrelated")
        assert "error_code" not in read(path)
    assert snap.metadata["a"] == read(base / store.PUB / "versions/a/V1/meta.yaml") == meta
    assert store.parse_yaml(payload["meta.yaml"]) == meta


@pytest.mark.parametrize("kind", ["delete", "recompile"])
def test_sync_semantic_failure_and_delete_forgeries(tmp_path, monkeypatch, kind):
    base = legacy(tmp_path)
    tx.bootstrap(base, seed_mode="empty")
    seen = []

    def fail(*args):
        seen.append(args[2])
        raise PublishError("conflicting_term")

    monkeypatch.setattr(engine, "build_generation" if kind == "delete" else "materialize", fail)
    with client(base) as tc:
        response = tc.delete(API + "docs/a") if kind == "delete" else tc.post(API + "docs/a/recompile")
        assert response.status_code == 422 and response.json() == {"detail": {"code": "invalid_ontology"}}
        m, = seen
        job = tc.get(API + "jobs/" + m.job_id).json()
        expected = "compile_failed" if kind == "delete" else "invalid_ontology"
        assert job["state"] == "ROLLED_BACK" and job["error_code"] == expected
        assert tc.get(API + "ready").status_code == 200
    if kind == "delete":
        path = tx._receipt(base, m)
        put(path, dict(read(path), error_code="invalid_ontology"))
        with pytest.raises(PublishError, match="private_error"):
            store.verify_static(base)
        for state in ("ROLLBACKING", "ROLLED_BACK"):
            valid = tx.replace(m, state=state, error_code="compile_failed", rollback_mode="allocated")
            tx._validate(valid)
            with pytest.raises(PublishError, match="invalid_rollback"):
                tx._validate(tx.replace(valid, error_code="invalid_ontology"))


def _full_tree_digest(base):
    return {p.relative_to(base).as_posix(): None if p.is_dir() else sha256(p.read_bytes()).hexdigest()
            for p in base.rglob("*")}


@contextmanager
def _forbid_base_mutations(base, monkeypatch, *, forbidden=()):
    before = _full_tree_digest(base)
    with monkeypatch.context() as mp:
        def check(path, write):
            if not isinstance(path, int) and Path(path).absolute().is_relative_to(base):
                assert not write, f"transient write: {path}"
                assert Path(path).name not in forbidden, f"unexpected read: {path}"

        def guard(fn, low=False):
            def invoke(path, mode="r", *args, **kw):
                check(path, mode & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC) if low
                      else any(flag in mode for flag in "wax+"))
                return fn(path, mode, *args, **kw)
            return invoke

        def mutation(fn):
            def invoke(path, *args, **kw):
                check(path, True)
                if fn.__name__ in ("rename", "replace", "link", "symlink"):
                    check(args[0], True)
                return fn(path, *args, **kw)
            return invoke

        for owner in (builtins, io):
            mp.setattr(owner, "open", guard(owner.open))
        mp.setattr(os, "open", guard(os.open, True))
        for name in ("mkdir", "rename", "replace", "remove", "unlink", "rmdir", "link", "symlink", "utime"):
            mp.setattr(os, name, mutation(getattr(os, name)))
        yield
    assert _full_tree_digest(base) == before


def cli(capsys, base, command, *args, exit_code=0):
    capsys.readouterr()
    rc = admin.main([command, "--base-dir", str(base), *map(str, args)])
    out = capsys.readouterr()
    assert rc == exit_code, out
    return json.loads(out.out)


def migration(base):
    legacy(base, ["compiled", "compiled"])
    extract(base, "a", [node("leaf", "mid"), node("shared", "upper", "X"), node("upper", "root", "Y")])
    extract(base, "b", [node("other", "mid")])
    put(base / GLOBAL, dict(ontology_tree=[node("root", children=[
        node("upper", "root", "Y", children=[node("shared", "upper", None, children=[
            node("mid", "shared")])])])]))
    return base


def test_metadata_only_no_open_no_writes_and_full_migration(tmp_path, capsys, monkeypatch):
    base = tmp_path / "library"
    base.mkdir()
    migration(base)
    for f in (".env", "meta/relations/knowledge_graph.yaml", "meta/ontology/entity_relations.yaml"):
        put(base / f, {"edges": []} if f != ".env" else {})
    offline(base, monkeypatch, [])
    def forbidden(*args, **kw):
        pytest.fail("full inventory or runtime configuration during metadata-only diagnosis")

    with monkeypatch.context() as mp:
        for owner in (store, admin):
            for name in ("load_compile_runtime_config", "inventory"):
                mp.setattr(owner, name, forbidden, raising=False)
        deny = {".env", "a.txt", "b.txt", "a", "b", "a.summary.yaml", "b.summary.yaml",
                "knowledge_graph.yaml", "entity_relations.yaml"}
        with _forbid_base_mutations(base, mp, forbidden=deny):
            report = cli(capsys, base, "check-legacy")
        assert report["local_markers_v1"] and report["unverified_checks"]
        assert report["dangling_parent_ref_count"] == 3 and report["dangling_parent_count"] == 2
        assert report["shared_ancestors"] == ["shared", "upper"] and report["shared_ancestor_note"]
    seed = tmp_path / "seed.yaml"
    with _forbid_base_mutations(base, monkeypatch):
        assert cli(capsys, base, "extract-legacy-seed", "--output", seed)["status"] == "ok"
    assert read(seed)["total_nodes"] == 4 and b"leaf" not in seed.read_bytes()
    tx.bootstrap(base, seed_ontology=seed)
    assert tree(base)["total_nodes"] == 6
    assert_searchable(base)
    with client(base) as tc:
        assert receipt(tc, post(tc, "upload", b"second generation"))["generation_id"] == "G2"
        assert tree(base)["total_nodes"] == 6
        assert_searchable(base)
        remove(tc, "a")
        assert tree(base)["total_nodes"] == 5 and b"leaf" not in store.encode(tree(base))
    assert resume(base) == "v2_active"


@pytest.mark.parametrize("other", [node("p", "r", "X"), node("p", definition="Y")])
def test_global_duplicate_conflicts_are_not_last_writer_wins(tmp_path, other):
    base = legacy(tmp_path, ["compiled"])
    extract(base, "a", [node("a", "p")])
    for rows in permutations([node("p", definition="X"), other]):
        put(base / GLOBAL, dict(ontology_tree=list(rows)))
        for fn in (store.diagnose_legacy_ontology, store.extract_legacy_seed):
            with pytest.raises(PublishError, match="conflicting_term"):
                fn(base)
    for rows in permutations([node("p"), node("p", definition="X")]):
        put(base / GLOBAL, dict(ontology_tree=list(rows)))
        assert store._flatten_legacy_global_ontology(base / GLOBAL)["p"]["definition"] == "X"


def test_single_shared_ancestor_and_cycle(tmp_path):
    base = legacy(tmp_path, ["compiled"])
    extract(base, "a", [node("a", "p"), node("r", definition="X")])
    put(base / GLOBAL, dict(ontology_tree=[node("p", "r"), node("r")]))
    assert store.diagnose_legacy_ontology(base)["shared_ancestors"] == ["r"]
    put(base / GLOBAL, dict(ontology_tree=[node("p", "r"), node("r", "p")]))
    with pytest.raises(PublishError, match="conflicting_term"):
        store.extract_legacy_seed(base)
    extract(base, "a", [node("a", "p")])
    with pytest.raises(PublishError, match="ontology_cycle"):
        store.extract_legacy_seed(base)


@pytest.mark.parametrize("hazard", [".env", "originals/sub/dir", "raw/a.meta.yaml", INDEX, DOC])
def test_cli_hazards_precede_configuration_and_all_file_opens(tmp_path, monkeypatch, capsys, hazard):
    base = legacy(tmp_path, ["compiled"])
    path = base / hazard
    if hazard in (".env", "originals/sub/dir"):
        actual = store.redirected
        monkeypatch.setattr(store, "redirected", lambda p: p == path or actual(p))
        put(path, {})
        code = "redirected_legacy_path"
    else:
        os.link(path, base / "alias")
        code = "unsafe_legacy_file"
    for owner in (store, admin):
        monkeypatch.setattr(owner, "load_compile_runtime_config", lambda *a: pytest.fail("config"), raising=False)
    with _forbid_base_mutations(base, monkeypatch, forbidden={p.name for p in base.rglob("*")}):
        result = cli(capsys, base, "extract-legacy-seed", "--output", base / "bad", exit_code=1)
    assert result == dict(status="blocked", code=code)


@pytest.mark.parametrize("v2", [False, True])
def test_cold_in_place_checks_with_bytecode_enabled(tmp_path, v2):
    for folder in ("api", "scripts"):
        shutil.copytree(Path(__file__).resolve().parents[1] / folder, tmp_path / folder,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env"))
    legacy(tmp_path)
    if v2:
        tx.bootstrap(tmp_path, seed_mode="empty")
    before = _full_tree_digest(tmp_path)
    env = dict(os.environ)
    for key in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH"):
        env.pop(key, None)
    cmd = "check-v2-compat" if v2 else "check-legacy"
    proc = subprocess.run([sys.executable, "scripts/publish_admin.py", cmd, "--base-dir", str(tmp_path)],
                          cwd=tmp_path, env=env, capture_output=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout)["status"] == "ok"
    assert before == _full_tree_digest(tmp_path)
    assert (tmp_path / ".runtime").exists() == v2


@pytest.mark.parametrize("state,code", [
    ("v1", "not_v2_active"), ("initializing", "not_v2_active"), ("corrupt", "generation_digest"),
    ("probe", "pending_recovery"), ("intake", "pending_recovery"), ("staging", "pending_recovery"),
    ("targets", "pending_recovery"), ("ok", None),
])
def test_audit_response_classes_and_no_writes(tmp_path, monkeypatch, capsys, state, code):
    base = legacy(tmp_path)
    cfg = load_compile_runtime_config(base)
    if state == "initializing":
        with monkeypatch.context() as mp, pytest.raises(Crash):
            crash_after(mp, "intent-local_bound")
            tx.bootstrap(base, seed_mode="empty")
    elif state != "v1":
        tx.bootstrap(base, seed_mode="empty")
    if state == "corrupt":
        put(base / store.PUB / "generations/G1/generation.yaml", {})
    if state == "probe":
        (cfg.transaction_dir / ".durable-probe").write_bytes(b"e005-durable-probe")
    if state == "intake":
        put(cfg.upload_intake_dir / "pending", {})
    if state in ("staging", "targets"):
        m = tx.prepare_manifest(base, "recompile", "a")
        if state == "staging":
            tx.write_staging_intent(base, m)
        else:
            tx.stage_transaction(base, cfg, m)
            put(base / tx.CLEANUP_INTENT, dict(tx._intent_header(base, m), phase="object_cleanup",
                                               targets=[{"path": "../foreign"}]))
    with _forbid_base_mutations(base, monkeypatch):
        report = cli(capsys, base, "check-v2-compat", exit_code=int(bool(code)))
    if code:
        assert report == dict(status="blocked", code=code)
    else:
        assert report["status"] == "ok"
        assert report["unverified_checks"] == ["library_lock_acquisition", "transaction_dir_durability_probe",
                                                "running_process_orphans", "deep_cleanup_target_verification"]


def test_seed_output_exclusions_and_validation_before_inventory(tmp_path, monkeypatch, capsys):
    base = tmp_path / "base"
    base.mkdir()
    legacy(base)
    txn = tmp_path / "external"
    monkeypatch.setenv("COMPILE_TRANSACTION_DIR", str(txn))
    cfg = load_compile_runtime_config(base)
    for p in (txn, cfg.upload_intake_dir, txn_lock_path(txn).parent):
        p.mkdir(parents=True, exist_ok=True)
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"keep")
    monkeypatch.setattr(store, "inventory", lambda *a: pytest.fail("premature inventory"))
    before = _full_tree_digest(tmp_path)
    for output in (base / "seed", txn / "seed", cfg.upload_intake_dir / "seed", txn_lock_path(txn),
                   txn_lock_path(txn).parent / "seed", tmp_path / "missing/seed", sentinel):
        assert cli(capsys, base, "extract-legacy-seed", "--output", output, exit_code=1)["status"] == "blocked"
    assert _full_tree_digest(tmp_path) == before


@pytest.mark.parametrize("failure", ["fsync", "rename", "link", "readback", "sync", "replace"])
def test_seed_publication_faults_preserve_foreign_names(tmp_path, monkeypatch, capsys, failure):
    base, parent = tmp_path / "base", tmp_path / "out"
    base.mkdir()
    parent.mkdir()
    legacy(base)
    output = parent / "seed.yaml"
    original_link, original_read = os.link, Path.read_bytes

    def link(src, dst):
        if failure == "link":
            raise OSError("disk")
        if failure == "rename":
            parent.rename(tmp_path / "moved")
            parent.mkdir()
            (parent / Path(src).name).write_bytes(b"sentinel")
            raise OSError("renamed")
        original_link(src, dst)
        if failure == "replace":
            output.unlink()
            output.write_bytes(b"sentinel")

    def readback(path):
        if path == output and failure == "readback":
            return b"wrong"
        return original_read(path)

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(Path, "read_bytes", readback)
    if failure == "sync":
        monkeypatch.setattr(admin.fs, "fsync_parent_directory", Mock(side_effect=OSError("sync")))
    if failure == "fsync":
        monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("fsync")))
    report = cli(capsys, base, "extract-legacy-seed", "--output", output, exit_code=1)
    assert report["code"] in {"publish_admin_failed", "write_verify_failed"}
    if failure == "rename":
        sentinel, = parent.iterdir()
        assert sentinel != output and sentinel.read_bytes() == b"sentinel"
    elif failure in ("fsync", "link"):
        assert not list(parent.iterdir())
    else:
        assert list(parent.iterdir()) == [output]
        if failure == "replace":
            assert original_read(output) == b"sentinel"
        else:
            assert store.parse_yaml(original_read(output))["ontology_tree"] == []


@pytest.mark.parametrize("mod,key", [(compiler, "COMPILE_ENABLE_THINKING"), (relate, "RELATE_ENABLE_THINKING")])
def test_thinking_defaults_and_dotenv(tmp_path, monkeypatch, mod, key):
    monkeypatch.setattr(mod, "BASE_DIR", tmp_path)
    monkeypatch.delenv(key, raising=False)
    provider = Mock()
    create = provider.chat.completions.create
    create.return_value.choices = [SimpleNamespace(message=SimpleNamespace(content="{}"))]
    for enabled in (False, True):
        if enabled:
            (tmp_path / ".env").write_text(key + "=true\n")
            mod._load_env()
        assert mod.llm_call(provider, "model", "system", "user") == {}
        assert create.call_args.kwargs["extra_body"] == {"enable_thinking": enabled}


def test_worker_thinking_distinct_and_environment_filtered(tmp_path, monkeypatch):
    legacy(tmp_path, ["compiled"] * 2)
    offline(tmp_path, monkeypatch, [])
    monkeypatch.setenv("COMPILE_UNRELATED", "forbidden")
    monkeypatch.setenv("COMPILE_ENABLE_THINKING", "true")
    monkeypatch.setenv("RELATE_ENABLE_THINKING", "false")
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        recompile(tc)
    assert [c[:3] for c in calls(tmp_path)] == [
        ["A", {"enable_thinking": True}, None], ["B", {"enable_thinking": True}, None],
        ["D", {"enable_thinking": False}, None]]


@pytest.mark.parametrize("v2", [False, True])
def test_both_ontology_routes(tmp_path, monkeypatch, v2):
    legacy(tmp_path)
    if v2:
        tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as main, old_client(tmp_path, monkeypatch) as old:
        for tc in (main, old):
            response = tc.get(API + "ontology")
            assert response.status_code == 200
            body = response.json()
            assert "last_updated" in body
            if v2:
                assert body == {**tree(tmp_path), "last_updated": None, "generation_id": "G1"}
            else:
                assert "generation_id" not in body


@pytest.mark.parametrize("status,code", [("compiled", "invalid_ontology"), ("error", "compile_failed"),
                                         ("error", None)])
def test_rejected_or_unsafe_worker_marker_is_not_an_ontology_failure(tmp_path, status, code):
    path = tmp_path / "sandbox/raw/a.meta.yaml"
    put(path, dict(status=status, error_code=code))
    assert not engine._ontology_failure_marker(tmp_path, "a")
    put(path, dict(status="error", error_code="invalid_ontology"))
    assert engine._ontology_failure_marker(tmp_path, "a")
    os.link(path, tmp_path / "alias")
    assert not engine._ontology_failure_marker(tmp_path, "a")


@pytest.mark.parametrize("damage,code", [
    ("id", "artifact_id_conflict"), ("compiling", "bootstrap_blocked"),
    ("cycle", "invalid_ontology"), ("missing", "dangling_parent"),
])
def test_legacy_structure_blocks_before_full_inventory(tmp_path, monkeypatch, damage, code):
    base = legacy(tmp_path, ["compiled"])
    if damage == "id":
        put(base / DOC, dict(doc_id="b", ontology_nodes=[]))
    elif damage == "compiling":
        put(base / "raw/a.meta.yaml", dict(id="a", status="compiling"))
    elif damage == "cycle":
        row = node("r")
        row["children"] = [row]
        extract(base, "a", [row])
    else:
        extract(base, "a", [node("a", "missing")])
    monkeypatch.setattr(store, "inventory", lambda *a: pytest.fail("entered inventory"))
    for fn in (store.diagnose_legacy_ontology, store.extract_legacy_seed):
        with pytest.raises(PublishError, match=code):
            fn(base)


def test_global_duplicate_nested_in_different_parents_and_alias_cycle(tmp_path):
    path = tmp_path / GLOBAL
    for rows in permutations([dict(term="p", children=[dict(term="leaf")]),
                              dict(term="q", children=[dict(term="leaf")])]):
        put(path, dict(ontology_tree=list(rows)))
        with pytest.raises(PublishError, match="conflicting_term"):
            store._flatten_legacy_global_ontology(path)
    row = node("loop")
    row["children"] = [row]
    put(path, dict(ontology_tree=[row]))
    with pytest.raises(PublishError, match="invalid_legacy_global_ontology"):
        store._flatten_legacy_global_ontology(path)


@pytest.mark.parametrize("bad", [{"parent": False}, {"children": {}}])
def test_generation_rejects_injected_historical_only_forms(tmp_path, bad):
    base = legacy(tmp_path, ["compiled"])
    tx.bootstrap(base, seed_mode="empty")
    snap = PublishedSnapshotReader(base).load()
    folder = base / "work"
    m = tx.prepare_manifest(base, "recompile", "a")
    engine.materialize(folder, snap, m, None)
    sandbox = folder / "sandbox"
    put(sandbox / SUMMARY, dict(doc_id="a", abstract="short"))
    put(sandbox / "meta/relations/a.relations.yaml", dict(doc_id="a", relations=[]))
    extract(sandbox, "a", [{**node("term"), **bad}])
    with pytest.raises(PublishError, match="invalid_ontology"):
        engine.build_generation(snap, folder, m)
    assert not (base / store.PUB / "generations/G2").exists()
