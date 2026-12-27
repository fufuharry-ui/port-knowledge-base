"""UI-W2 offline cases. Only synthetic directories and bound in-memory snapshots."""
import os
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import main, workspace_orchestrator as w


URL = "/api/v1/workspace/evidence/"
RECOVERY = {"detail": {"code": "recovery_required"}}


@pytest.fixture
def site(tmp_path, monkeypatch):
    for sub in ("wiki", "raw"):
        (tmp_path / sub).mkdir()
    (tmp_path / "wiki/index.yaml").write_bytes(
        b"documents: [{id: a, title: indexed, status: raw, error_message: private}]")
    (tmp_path / "raw/a.meta.yaml").write_bytes(
        b"id: a\ntitle: authoritative\nstatus: compiled\nsource_type: txt\nchar_count: 42\ningested_at: now")
    (tmp_path / "raw/a.txt").write_bytes("# 第一章 安全\n🚀".encode())
    (tmp_path / "wiki/a.summary.yaml").write_bytes(b"doc_id: a\nabstract: test")
    for name in ("_load_index", "_load_document_catalog", "get_llm_client"):
        monkeypatch.setattr(main, name, Mock(side_effect=AssertionError(name)))
    app = main.create_app(tmp_path, allow_unmanaged=True, allow_path_override=True)
    return TestClient(app), tmp_path


def manage(client, base, monkeypatch, snap=None):
    runtime = NS(resolved_base=base, readiness=Mock(), txn_dir_lock=None)
    runtime.readiness.snapshot.return_value = ("ready", None)
    client.app.state.runtime = runtime
    loader = Mock(return_value=snap)
    monkeypatch.setattr(main, "_request_snapshot", loader)
    return loader


@pytest.mark.parametrize("root", [None, "", 3, {}, "relative", "a\0b"])
def test_c1_pregate_cors(site, root, monkeypatch):
    client, _ = site
    loader = manage(client, root, monkeypatch)
    probe = Mock(side_effect=AssertionError)
    monkeypatch.setattr(main, "_runtime_base_dir", probe)
    headers = {"Origin": "http://localhost:3000"}
    for method, path in (("GET", URL + "a"), ("POST", URL[:-1]), ("DELETE", URL + "a/b")):
        r = client.request(method, path, headers=headers)
        assert r.status_code == 503 and r.json() == RECOVERY
        assert r.headers["access-control-allow-origin"] == headers["Origin"]
    assert client.options(URL + "a", headers={**headers, "Access-Control-Request-Method": "GET"}).status_code == 200
    assert "access-control-allow-origin" not in client.get(URL + "a", headers={"Origin": "http://bad"}).headers
    loader.assert_not_called()
    probe.assert_not_called()
    assert client.get(URL[:-1] + "2").status_code == 404
    loader.assert_called_once()


def test_c1_fail_closed(site, monkeypatch):
    client, base = site
    client.app.state.allow_unmanaged = 1
    assert client.get(URL + "a").json() == RECOVERY
    loader = manage(client, base, monkeypatch)
    client.app.state.runtime.readiness.snapshot.return_value = ("recovering", None)
    assert client.get(URL + "a").json() == RECOVERY
    loader.assert_not_called()
    client.app.state.runtime.readiness.snapshot.return_value = ("ready", None)
    loader.side_effect = HTTPException(503)
    assert client.get(URL + "a").json() == RECOVERY
    loader.side_effect = None
    monkeypatch.setattr(main, "_runtime_base_dir", lambda rt: base / "other")
    assert client.get(URL + "a").json() == RECOVERY


@pytest.mark.parametrize("key,value,code", [
    ("x", "1", "unexpected_query_param"), ("ver", "V01", "invalid_version"),
    ("ver", "V" + "1"*16, "invalid_version"), ("cid", "C１", "invalid_compile_id"),
    ("section", " ", "invalid_section"), ("section", "a\n", "invalid_section"),
    ("section", "🚀"*121, "invalid_section"),
    *[(k, v, "invalid_pagination") for k, vs in (
        ("offset", ["00", "-1", "０", "1\n", "20000001", "1"*11]), ("limit", ["999", "05000", "50001"])
    ) for v in vs],
])
def test_c2_query(site, key, value, code):
    r = site[0].get(URL + "a", params={key: value})
    assert r.status_code == 422 and r.json()["detail"]["code"] == code


@pytest.mark.parametrize("name", ["CON", "aux.log", "LPT9.md", "com1", "a.", "a:b", "a*", "a%3F", "a%22", "a|", "..a"])
def test_c2_name(site, name):
    r = site[0].get(URL + name)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_doc_id"


def test_c3_v1_metadata_and_degradation(site):
    client, root = site
    assert client.get(URL + "a?ver=V1&ver=V1").json()["detail"]["code"] == "duplicate_query_param"
    assert client.get(URL + "a/b").status_code == 404
    assert client.get(URL + "b").status_code == 404
    r = client.get(URL + "a?ver=V1&cid=C1")
    assert r.status_code == 200 and "private" not in r.text
    d = r.json()
    assert d["doc"] == dict(doc_id="a", title="authoritative", status="compiled", source_type="txt",
                            char_count=42, ingested_at="now", searchable=True, doc_version_id=None, compile_id=None)
    assert d["summary"]["trust"] == "v1_compat" and d["content_kind"] == "extracted_text"
    assert [n["code"] for n in d["notices"]] == ["version_changed", "compile_changed"]
    (root / "wiki/a.summary.yaml").write_bytes(b"doc_id: b\nabstract: x")
    body = root / "raw/a.txt"
    body.write_bytes(b"\xff")
    for _ in range(2):
        d = client.get(URL + "a").json()
        assert d["summary"] is None and not d["body_available"] and d["body_sha256"] is None
        assert d["notices"] == [{"doc_id": "a", "code": "focus_doc_body_unavailable"}]
        body.unlink(missing_ok=True)
    (root / "wiki/index.yaml").unlink()
    assert not client.get(URL + "a").json()["doc"]["searchable"]


@pytest.mark.parametrize("file,payload", [
    ("wiki/index.yaml", b"documents: []\ndocuments: []"), ("wiki/index.yaml", b"documents: [{id: a}, {id: a}]"),
    ("wiki/index.yaml", b"["), ("raw/a.meta.yaml", b"id: b"), ("raw/a.meta.yaml", b"id: a\nid: a"),
    ("raw/a.meta.yaml", b"\xff"),
])
def test_c3_strict(site, file, payload):
    (site[1] / file).write_bytes(payload)
    assert site[0].get(URL + "a").json() == RECOVERY


@pytest.mark.parametrize("file,limit", [
    ("wiki/index.yaml", "MAX_V1_INDEX_BYTES"), ("raw/a.meta.yaml", "MAX_V1_META_BYTES"),
    ("raw/a.txt", "MAX_V1_EVIDENCE_BYTES"), ("wiki/a.summary.yaml", "MAX_V1_SUMMARY_BYTES"),
])
def test_c17_size_and_link(site, monkeypatch, file, limit):
    client, base = site
    with monkeypatch.context() as patch:
        patch.setattr(w, limit, 1)
        assert client.get(URL + "a").json() == RECOVERY
    os.link(base / file, base / "alias")
    assert client.get(URL + "a").json() == RECOVERY


@pytest.mark.parametrize("change", ["identity", "bytes", "missing", "appeared", "404", "degraded"])
def test_c18_exit_checks(site, monkeypatch, change):
    client, base = site
    original = w._V1PhysicalRoot.verify_unchanged
    body = base / "raw/a.txt"
    if change == "degraded":
        body.unlink()

    def mutate(self):
        if change == "identity":
            old = body.rename(base / "old")
            body.write_bytes(old.read_bytes())
        elif change == "bytes":
            stamp = body.stat()
            body.write_bytes(b"x" * stamp.st_size)
            os.utime(body, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        elif change == "missing":
            body.unlink()
        else:
            (base / ("raw/b.txt" if change == "404" else "raw/a.txt")).write_bytes(b"new")
        original(self)

    monkeypatch.setattr(w._V1PhysicalRoot, "verify_unchanged", mutate)
    assert client.get(URL + ("b" if change == "404" else "a")).json() == RECOVERY


@pytest.mark.skipif(os.name != "nt", reason="Windows handle contract")
def test_c18_windows_preread_parent_and_no_delete(site, monkeypatch):
    _, base = site
    with w._V1PhysicalRoot(base) as root:
        with pytest.raises(OSError):
            (base / "raw").rename(base / "moved")
        original = w._win_final_path
        accessed = Mock(side_effect=AssertionError)
        monkeypatch.setattr(w.os, "fdopen", accessed)
        monkeypatch.setattr(w, "_win_final_path", lambda h: str(base / "wrong") if h not in root.handles.values()
                            else original(h))
        with pytest.raises(ValueError):
            root.read("raw", "a.txt", 100)
        accessed.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd contract")
@pytest.mark.parametrize("target", ["base", "raw", "file"])
def test_c18_posix_drift_between_open_and_read(site, monkeypatch, target):
    import shutil

    _, base = site
    path = {"base": base, "raw": base / "raw", "file": base / "raw/a.txt"}[target]
    moved = path.parent / f"{path.name}.old"
    assert not os.path.lexists(moved)
    target_file_id = w._posix_id(os.lstat(base / "raw/a.txt"))
    swapped = []
    original = os.fstat
    fdopen_mock = Mock(side_effect=AssertionError)

    def swap(fd):
        st = original(fd)
        if not swapped and w._posix_id(st) == target_file_id:
            swapped.append(True)
            path.rename(moved)
            path.touch() if target == "file" else path.mkdir()
        return st

    try:
        with w._V1PhysicalRoot(base) as root:
            with monkeypatch.context() as mp:
                mp.setattr(os, "fstat", swap)
                mp.setattr(os, "fdopen", fdopen_mock)
                with pytest.raises(ValueError):
                    root.read("raw", "a.txt", 100)
            assert swapped == [True]
            fdopen_mock.assert_not_called()
    finally:
        if moved.is_dir():
            shutil.rmtree(moved)
        elif moved.is_file():
            moved.unlink()


@pytest.mark.parametrize("status", ["compiled", "legacy_raw", "legacy_error", "deleted"])
def test_c4_snapshot(site, monkeypatch, status):
    client, base = site
    state = dict(doc_version_id="V2", status=status, original_present=True)
    if status == "compiled":
        state["compile_id"] = "C2"
    snap = NS(base=base, row=dict(generation_id="G2"), documents={"a": state}, texts={"a": "🚀"},
              metadata={"a": {"id": "a"}}, summaries={"a": dict(doc_id="a", abstract="a")},
              catalog=lambda: [dict(id="a", searchable=status == "compiled", **state)])
    manage(client, base, monkeypatch, snap)
    failed = Mock()
    monkeypatch.setattr(main, "_stream_failure", failed)
    r = client.get(URL + "a?ver=V2&cid=C2")
    if status == "deleted":
        assert r.status_code == 404
        return
    d = r.json()
    assert d["original_present"] and d["requested_ver_matched"] and d["slice_chars"] == 1
    assert d["requested_cid_matched"] == (status == "compiled")
    monkeypatch.setattr(w, "MAX_V2_EVIDENCE_CHARS", 0)
    assert client.get(URL + "a").json()["detail"]["code"] == "evidence_too_large"
    failed.assert_not_called()
    snap.texts.clear()
    missing = client.get(URL + "a")
    if status == "legacy_error":
        assert not missing.json()["body_available"]
    else:
        assert missing.json() == RECOVERY
        assert isinstance(failed.call_args.args[2], w.PublishError)


def test_c13_outline_and_paging(site):
    client, base = site
    text = "# A\x00B#\r\n第二章 技术 要求\n" + "🚀"*1001
    (base / "raw/a.txt").write_bytes(text.encode())
    d = client.get(URL + "a", params={"section": "技术要求", "limit": 1000}).json()
    assert d["sections"][0]["title"] == "A B#"
    assert d["offset"] == text.index("第二") and d["slice_chars"] == 1000
    assert d["has_more"] and d["body_slice"] == text[d["offset"]:d["next_offset"]]
    assert client.get(URL + "a?offset=20000000&limit=50000").json()["slice_chars"] == 0
    items, truncated = w._outline("# " + "🚀"*200 + "\n# 标题\n"*201)
    assert truncated and len(items) == 200 and len(items[0]["title"]) == 120 and items[0]["char_end"] == 202
    rows = w._outline("# A b\n# AB\n1. 要求\n2. 要求\n# 共同要点\n# 共同说明")[0]
    for q, i, ambiguous in [("ab", 0, True), ("要求", 2, True), ("共同", None, True),
                             ("要点", 4, False), ("点", None, False), ("未知", None, False)]:
        assert w._match_evidence_section(rows, q) == (rows[i] if i is not None else None, ambiguous)


def test_c13_trailing_space_in_numeric_section(site):
    client, base = site
    (base / "raw/a.txt").write_bytes("# 第一章 1".encode("utf-8"))
    response = client.get(URL + "a", params={"section": "1 "})
    assert response.status_code == 200
    data = response.json()
    assert data["matched_section"] == data["sections"][0] == dict(title="第一章 1", char_start=0, char_end=7)
    assert data["section_ambiguous"] is False


@pytest.mark.parametrize("q,n", [
    ("12篇", 4), ("十二篇", 4), ("多篇", 4), ("全部方案与2篇", 4), ("2篇全部指标", 2),
    ("3篇", 3), ("两篇和三者", 3), ("三方对比", 3), ("2篇再加第三篇", 3), ("第二章和第三章", 4),
    ("第三方检测", 4), ("第三者责任", 4), ("两篇的第三方检测", 2), ("二篇", 2),
    ("《甲》《乙》《丙》《丁》三者", 4), ("《甲》《乙》《丙》《丙》", 3), ("普通问题", 4),
    ("十二篇对比两篇", 4), ("十二篇三方对比", 4), ("二十二篇对比两篇", 4),
    ("一百零二篇", 4), ("一百零三篇", 4), ("对比第二篇和第三篇", 4),
    ("对比第十一篇和第十二篇", 4), ("比较两篇：第一篇和第三篇", 2),
    ("比较两篇：第一篇和第十二篇", 2), ("比较两篇：第一篇和第12篇", 2),
])
def test_c14_limit(q, n):
    assert w._compare_target_limit(q) == n


@pytest.mark.parametrize("fallback", [True, False])
def test_c25_limit_through_answer(monkeypatch, fallback):
    rows = [dict(id=i) for i in "abcd"]
    req = w.WorkspaceTurnRequest(query="比较两篇", context={"doc_id": "d"})
    deps = NS(load_index=lambda: dict(documents=rows), load_catalog=lambda: rows, load_ontology=lambda: {},
              get_client=object, layer1=Mock(return_value=rows), layer2=Mock(return_value=[] if fallback else rows),
              answer=Mock(return_value=iter(["ok"])))
    backup = Mock(return_value=rows)
    monkeypatch.setattr(w.search, "select_layer2_fallback", backup)
    monkeypatch.setattr(w.search, "_build_layer3_context_detailed", lambda q, top, *a, **kw: ("", "", top))
    monkeypatch.setattr(w, "_observe_audit", lambda *a: ({}, {}))
    events = list(w._turn_events(req, None, deps, None, threading.Event()))
    assert deps.layer2.call_args.kwargs["top_k"] == 2
    if fallback:
        assert backup.call_args.kwargs["limit"] == 2
    assert [r["id"] for r in deps.answer.call_args.kwargs["prepared_context"][2]] == ["d", "a"]
    assert [r["doc_id"] for r in events[-1]["sources"]] == ["d", "a"]
