import hashlib
from pathlib import Path

import pytest
import yaml

from api.publish_binding import PublishError


def store():
    from importlib.util import find_spec
    assert find_spec("api.publish_store"), "missing publish store"
    from api import publish_store
    return publish_store


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(yaml.safe_dump(value, allow_unicode=True).encode())


def legacy(base, statuses=("compiled", "raw", "error")):
    index = []
    for doc, status in zip("abcdef", statuses):
        data = ("original-" + doc).encode()
        if status != "error":
            (base / "originals").mkdir(exist_ok=True)
            (base / f"originals/{doc}").write_bytes(data)
            (base / "raw").mkdir(exist_ok=True)
            (base / f"raw/{doc}.txt").write_bytes(data)
        put(base / f"raw/{doc}.meta.yaml", dict(
            id=doc, status=status, title=doc, source_original=f"originals/{doc}",
            file_hash="sha256:" + hashlib.sha256(data).hexdigest()))
        if status == "compiled":
            index.append(dict(id=doc, abstract_short="short", title="Title" + doc))
            put(base / f"wiki/{doc}.summary.yaml", dict(doc_id=doc, abstract="short"))
            put(base / f"meta/ontology/{doc}.ontology.yaml", dict(doc_id=doc, ontology_nodes=[]))
    put(base / "wiki/index.yaml", {"documents": index})
    return base


def test_inventory_preserves_uncompiled_docs_and_reports_orphans(tmp_path):
    s = store()
    paths = ["originals/x", "raw/x.txt", "wiki/x.summary.yaml",
             "meta/ontology/x.ontology.yaml", "meta/relations/x.relations.yaml"]
    legacy(tmp_path)
    for path in paths:
        put(tmp_path / path, {})
    inv = s.inventory(tmp_path, s.EMPTY_SEED)
    assert sorted(inv.unreferenced_legacy_files) == sorted(paths)
    assert inv.documents["b"]["status"] == "legacy_raw"
    assert inv.documents["c"]["status"] == "legacy_error"
    assert inv.documents["c"]["original_present"] is False
    assert [d["id"] for d in inv.index["documents"]] == ["a"]
    assert set(inv.derived) == {"a"}


@pytest.mark.parametrize("path", [
    "raw/a.meta.yaml", "raw/a.txt", "raw/b.txt", "wiki/a.summary.yaml",
    "meta/ontology/a.ontology.yaml", "wiki/index.yaml", "originals/a", "originals/b",
])
def test_missing_required_input_blocks(tmp_path, path):
    s = store()
    legacy(tmp_path)
    (tmp_path / path).unlink()
    with pytest.raises(PublishError):
        s.inventory(tmp_path, s.EMPTY_SEED)
    assert not (tmp_path / "meta/published").exists()


@pytest.mark.parametrize("path,fields", [
    ("raw/a.meta.yaml", {"id": "b"}), ("raw/b.meta.yaml", {"status": "compiling"}),
    ("raw/b.meta.yaml", {"file_hash": "abcd"}), ("raw/a.meta.yaml", {"source_original": "../a"}),
    ("raw/c.meta.yaml", {"source_original": "C:/outside"}),
    ("wiki/index.yaml", {"documents": [{"id": "b"}]}),
    ("wiki/index.yaml", {"documents": [{"id": "x"}]}),
    ("wiki/index.yaml", {"documents": [{"id": "a"}, {"id": "a"}]}),
    ("wiki/a.summary.yaml", {"doc_id": "b"}),
    ("meta/ontology/a.ontology.yaml", {"ontology_nodes": [{"term": "x", "parent": "n"}]}),
    ("meta/ontology/entity_relations.yaml", {"edges": "bad"}),
    ("meta/relations/knowledge_graph.yaml", {"edges": [0]}),
])
def test_inventory_rejects_damage(tmp_path, path, fields):
    s = store()
    p = legacy(tmp_path) / path
    put(p, {**(yaml.safe_load(p.read_bytes()) if p.exists() else {}), **fields})
    with pytest.raises(PublishError):
        s.inventory(tmp_path, s.EMPTY_SEED)


@pytest.mark.parametrize("doc", ["a", "b", "c"])
def test_existing_original_hash_is_mandatory(tmp_path, doc):
    s = store()
    (legacy(tmp_path) / f"originals/{doc}").write_bytes(b"changed")
    with pytest.raises(PublishError, match="hash"):
        s.inventory(tmp_path, s.EMPTY_SEED)


@pytest.mark.parametrize("nodes", [
    [dict(term="x", parent="x")],
    [dict(term="x", parent="unknown")],
    [dict(term="x", definition="one"), dict(term="x", definition="two")],
    [dict(term="a", parent="b"), dict(term="b", parent="c"), dict(term="c", parent="a")],
    [dict(term="z", children=[dict(term="y", parent="x")])],
])
def test_strict_ontology_rejects_disconnected_or_conflicting_definitions(nodes):
    with pytest.raises(PublishError):
        store().ontology_tree({"ontology_tree": nodes}, [])


def test_all_registered_terms_reachable():
    tree = store().ontology_tree({"ontology_tree": [{"term": "x"}]}, [
        [{"term": "z", "parent": "y"}, {"term": "y", "parent": "x"}]])
    assert tree["total_nodes"] == 3
    assert tree["ontology_tree"][0]["children"][0]["children"][0]["term"] == "z"


def test_ledger_prefixes_accept_proven_successor_but_not_truncation_or_extra_id(tmp_path):
    s = store()
    first = s.ledger_bytes(["a"])
    both = s.ledger_bytes(["a", "b"])
    ledger = tmp_path / "ids"
    s.append_ledger(ledger, first)
    s.append_ledger(ledger, both)
    rows = [dict(allocated_ids=["a"], ledger_watermark=s.watermark(first)),
            dict(allocated_ids=["b"], ledger_watermark=s.watermark(both))]
    s.prove_allocations(both, rows, ["a", "b"])
    for payload, registry in [(first, ["a"]), (s.ledger_bytes(["a", "b", "c"]), ["a", "b", "c"]),
                              (both, ["a"])]:
        with pytest.raises(PublishError):
            s.prove_allocations(payload, rows, registry)
    with pytest.raises(PublishError):
        s.append_ledger(ledger, first)
    assert ledger.read_bytes() == both


@pytest.mark.parametrize("key,value", [("bytes_len", False), ("line_count", -1),
                                        ("prefix_sha256", "0"*64), ("line_count", 2)])
def test_watermark_schema_and_hash(key, value):
    s = store()
    ledger = s.ledger_bytes(["a"])
    wm = s.watermark(ledger)
    with pytest.raises(PublishError):
        s.prove_allocations(ledger, [dict(allocated_ids=["a"], ledger_watermark=wm),
                                    dict(allocated_ids=["a"], ledger_watermark={**wm, key:value})], ["a"])


@pytest.mark.parametrize("content", ["empty", "torn", "foreign", "payload", "wrong_slot", "owned"])
def test_private_claim_cleanup_requires_evidence(tmp_path, content):
    s = store()
    claim = s.claim("job", "g", "generations/G1")
    private = tmp_path / claim["building"]
    private.mkdir(parents=True)
    if content == "torn":
        (private / ".owner.yaml.x.tmp").write_text("job_id: [")
    elif content == "foreign":
        put(private / ".owner.yaml.x.tmp", {"library_id": "foreign"})
    elif content == "payload":
        (private / "data").write_bytes(b"x")
    elif content in ("owned", "wrong_slot"):
        put(private / ".owner.yaml", dict(job_id="job", library_id="lib",
                                           claim_slot="g" if content == "owned" else "x"))
    if content in ("empty", "torn", "owned"):
        s.remove_claims(tmp_path, [claim], "job", "lib", set())
        assert not private.exists()
    else:
        with pytest.raises(PublishError):
            s.remove_claims(tmp_path, [claim], "job", "lib", set())
        assert private.exists()


def test_formal_claim_no_delete_without_owner_or_when_referenced(tmp_path):
    s = store()
    claim = s.claim("job", "g", "generations/G1")
    target = tmp_path / claim["target"]
    target.mkdir(parents=True)
    with pytest.raises(PublishError):
        s.remove_claims(tmp_path, [claim], "job", "lib", set())
    put(target / ".owner.yaml", dict(job_id="job", library_id="lib", claim_slot="g"))
    with pytest.raises(PublishError):
        s.remove_claims(tmp_path, [claim], "job", "lib", {"generations/G1"})
    assert target.exists()


@pytest.mark.parametrize("change", ["tail", "truncate", "registry", "current", "terminal",
                                    "digest", "history", "tmp", "accepted_only", "payload", "ok"])
def test_static_proof_requires_independent_history_receipts_and_all_objects(tmp_path, change):
    s = store()
    base = legacy(tmp_path)
    root = base / s.PUB
    put(root / "binding.yaml", dict(schema_version=2, state="active", library_id="lib",
                                    bound_transaction_dir=str(tmp_path / "tx")))
    inv = s.inventory(base, s.EMPTY_SEED)
    claims = s.bootstrap_claims(inv, "job")
    seed_hash = s.sha(s.EMPTY_SEED)
    seed = root / f"seeds/{seed_hash}.yaml"
    seed.parent.mkdir()
    seed.write_bytes(s.EMPTY_SEED)
    generation = s.build_bootstrap(root, inv, claims, "lib", "job", seed_hash)
    payload = s.ledger_bytes(["a", "b", "c"])
    row = dict(schema_version=2, library_id="lib", kind="bootstrap", job_id="job", state="COMMITTED",
               generation_id="G1", generation_sha256=generation, seed_sha256=seed_hash,
               allocated_ids=["a", "b", "c"], ledger_watermark=s.watermark(payload))
    put(root / "current.yaml", row)
    put(root / "applied_history.yaml", [row])
    receipt = base / s.RECEIPTS / "terminal/job.yaml"
    put(receipt, row)
    ids = ["a", "b", "c"]
    if change == "tail":
        ids.append("d")
    elif change in ("truncate", "registry"):
        ids.pop()
    elif change == "current":
        put(root / "current.yaml", {**row, "generation_id": "G2"})
    elif change == "terminal":
        receipt.write_bytes(b"[")
    elif change == "history":
        put(root / "applied_history.yaml", [])
    elif change == "digest":
        put(receipt, {**row, "generation_sha256": "0"*64})
    elif change == "tmp":
        receipt.with_suffix(".yaml.t.tmp").touch()
    elif change == "accepted_only":
        put(base / s.RECEIPTS / "accepted/job.yaml", row)
        receipt.unlink()
    elif change == "payload":
        (root / "versions/a/V1/raw.txt").write_bytes(b"tampered")
    put(root / "id_registry.yaml", {"ids": ids})
    (root / "id_allocations.jsonl").write_bytes(payload if change == "registry" else s.ledger_bytes(ids))
    if change == "ok":
        assert s.verify_static(base) == row
    else:
        with pytest.raises(PublishError):
            s.verify_static(base)


def indexless_library(base, statuses):
    legacy(base, statuses)
    (base / "wiki/index.yaml").unlink()


@pytest.mark.parametrize("statuses", [(), ("raw",)], ids=["empty", "raw-only"])
def test_p6_indexless_view_matches_until_index_changes(tmp_path, statuses):
    from api.publish_transactions import bootstrap

    indexless_library(tmp_path, statuses)
    result = bootstrap(tmp_path, seed_mode="empty")
    assert result["status"] == "v2_active"
    assert result["documents"] == len(statuses) and result["active"] == 0
    index = tmp_path / "wiki/index.yaml"
    assert not index.exists()
    verify = store().verify_legacy_view_matches_published
    assert verify(tmp_path) == "matched"

    index.write_bytes(b"documents: [")
    assert verify(tmp_path) == "diverged"
    put(index, {"documents": [{"id": "a", "abstract_short": "new entry"}]})
    assert verify(tmp_path) == "diverged"


def test_reservation_tail_must_belong_to_the_exact_job():
    s = store()
    rows = [dict(job_id=j, kind="recompile", doc_id="a", reserved_doc_version_id="V1",
                 reserved_generation_id=f"G{i}", reserved_compile_id=f"C{i}")
            for i, j in enumerate(("J1", "J2"), 2)]
    data = b""
    for row in rows:
        data += s.reservation_line(row)
        row["reservation_watermark"] = s.watermark(data)
    s.prove_reservations(data, rows, {"a": {"compile_id": "C1", "doc_version_id": "V1"}})
    rows[0]["reservation_watermark"] = s.watermark(data)
    with pytest.raises(PublishError):
        s.prove_reservations(data, rows, {})


def test_extended_manifest_is_all_or_nothing(tmp_path):
    from api import publish_transactions as tx
    from test_publish_transactions_v2 import regular
    folder, m, _ = regular(tmp_path)
    old = tx.serialize_v2_manifest(m)
    assert len(old) == 26 and len(tx.asdict(m)) == 36
    assert tx.load_v2_manifest(folder) == m
    for row in (dict(old, base_generation_id=None), dict(tx.asdict(m), base_generation_id="G1")):
        put(folder / "manifest.yaml", row)
        with pytest.raises(PublishError):
            tx.load_v2_manifest(folder)
