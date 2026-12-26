"""Legacy guards and an offline test entry point for a checkout containing private data.

Run this file directly to exercise the full suite using synthetic inputs only.
"""


def _offline_regression(*, focused=False):
    import os
    from pathlib import Path
    import shutil
    import subprocess
    import sys
    import tempfile

    root = Path(__file__).resolve().parents[1]
    targets = (["tests/test_publish_crash_and_concurrency_v2.py", "tests/test_publish_engine_e2e.py",
                "tests/test_publish_reader_and_cache.py", "tests/test_legacy_cli_v2_guards.py"]
               if focused else ["tests"])
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix=".rf03b-") as location:
        work = Path(location)
        for name in ("api", "scripts", "app", "tests"):
            shutil.copytree(root / name, work / name, ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", ".env"))
        for directory in ("wiki", "raw", "originals", "meta/ontology", "meta/relations", "tmp"):
            (work / directory).mkdir(parents=True, exist_ok=True)
        for name, payload in {
            "wiki/log.md": "offline\n",
            "wiki/index.yaml": "documents: []\n",
            "meta/ontology/global_ontology.yaml": "ontology_tree: [{term: test, children: []}]\ntotal_nodes: 1\n",
            "meta/relations/knowledge_graph.yaml": "edges: [{source: a, target: b, type: same_topic}]\n",
        }.items():
            (work / name).write_text(payload, encoding="utf8")
        env = {k:v for k,v in os.environ.items()
               if not k.startswith(("COMPILE_", "EMBEDDING_", "OPENAI_", "PKB_"))
               and not k.endswith(("_MODEL", "_API_KEY", "_BASE_URL"))
               and k not in {"PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}}
        tmp = str(work / "tmp")
        env.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp, HTTP_PROXY="http://127.0.0.1:9",
                   HTTPS_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9",
                   NO_PROXY="localhost,127.0.0.1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.call([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "--tb=short", "--basetemp", "t",
                                "-p", "pytest_asyncio.plugin", *targets, "-rs"], cwd=work, env=env)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rf03b", action="store_true", help="Run only the four RF-03B regression files")
    raise SystemExit(_offline_regression(focused=parser.parse_args().rf03b))


import pytest
from api import publish_binding as binding
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import put


@pytest.mark.parametrize("marker", ["meta/published", ".runtime/job-receipts", binding.EXTERNAL,
                                    ".runtime/v2-staging-intent.yaml", ".runtime/v2-cleanup-intent.yaml"])
def test_zero_writes_even_before_lock(tmp_path, marker, monkeypatch):
    from scripts import doc_admin
    base = tmp_path / "base"
    external = tmp_path / "external"
    monkeypatch.setenv("COMPILE_TRANSACTION_DIR", str(external))
    if marker == binding.EXTERNAL:
        put(external / marker, dict(schema_version=2, library_id="other", state="active",
                                   bound_base_dir=str(tmp_path / "elsewhere")))
    else:
        put(base / marker, {})
    put(base / "raw/a.meta.yaml", {"id": "a", "status": "raw"})
    before = set(tmp_path.rglob("*")), snapshot(tmp_path)
    with pytest.raises(binding.PublishError):
        doc_admin.prepare_doc_compile("a", base)
    assert before == (set(tmp_path.rglob("*")), snapshot(tmp_path))


def test_non_directory_published_marker_blocks_before_child_probe(tmp_path, monkeypatch):
    import errno
    from pathlib import Path
    from scripts import doc_admin

    base = tmp_path / "base"
    monkeypatch.setenv("COMPILE_TRANSACTION_DIR", str(tmp_path / "external"))
    put(base / "meta/published", {})
    put(base / "raw/a.meta.yaml", {"id": "a", "status": "raw"})
    child = base / binding.LOCAL
    original_lstat = Path.lstat

    def lstat(path):
        if path == child:
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(path))
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    before = set(tmp_path.rglob("*")), snapshot(tmp_path)
    with pytest.raises(binding.PublishError, match="^not_a_directory$"):
        binding.present(child)
    with pytest.raises(binding.PublishError, match="^legacy_write_forbidden$"):
        doc_admin.prepare_doc_compile("a", base)
    assert before == (set(tmp_path.rglob("*")), snapshot(tmp_path))


def test_all_legacy_writes_block_even_with_forged_environment(tmp_path, monkeypatch):
    from scripts import compile, relate, rebuild_ontology, doc_admin, ingest
    from api.publish_transactions import bootstrap
    from test_publish_store_and_allocations import legacy
    legacy(tmp_path)
    bootstrap(tmp_path, seed_mode="empty")
    for module in (compile, relate, rebuild_ontology, doc_admin, ingest):
        monkeypatch.setattr(module, "BASE_DIR", tmp_path)
    monkeypatch.setenv("PKB_V2_JOB", "forged")
    monkeypatch.setenv("PKB_V2_SANDBOX", str(tmp_path))
    before = snapshot(tmp_path)
    for fn in (lambda: compile.compile_doc("a", None, "", ""), lambda: relate.write_relations("a",[]),
               rebuild_ontology.main, lambda: doc_admin.remove_doc("a"),
               lambda: ingest.ingest_file(tmp_path / "originals/a")):
        with pytest.raises(binding.PublishError):
            fn()
        assert snapshot(tmp_path) == before


def test_nested_write_blocks_bootstrap_until_done(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import portalocker
    from scripts import ingest
    from api.publish_transactions import bootstrap
    file = tmp_path / "originals/item.txt"
    file.parent.mkdir()
    file.write_bytes(b"example")
    entered, release = threading.Event(), threading.Event()
    original = ingest.publish_prepared_ingest

    def paused(*a, **kw):
        entered.set()
        assert release.wait(30)
        return original(*a, **kw)

    monkeypatch.setattr(ingest, "publish_prepared_ingest", paused)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(ingest.ingest_file, file, base_dir=tmp_path)
        try:
            assert entered.wait(30)
            with pytest.raises(portalocker.exceptions.LockException):
                bootstrap(tmp_path, seed_mode="empty")
        finally:
            release.set()
        assert task.result()["id"]
    assert bootstrap(tmp_path, seed_mode="empty")["documents"] == 1


@pytest.mark.parametrize("which", ["staging","cleanup"])
def test_reserved_intent_paths_before_lock(tmp_path, monkeypatch, which):
    from scripts import doc_admin
    monkeypatch.setenv("COMPILE_TRANSACTION_DIR", f".runtime/v2-{which}-intent.yaml/txn")
    with pytest.raises(ValueError):
        doc_admin.prepare_doc_compile("a", tmp_path)
    assert not list(tmp_path.iterdir())


def test_v1_get_jobs_404_and_legacy_query(tmp_path):
    from fastapi.testclient import TestClient
    from api.main import create_app
    from test_publish_transactions_v2 import regular
    from test_publish_bootstrap_and_recovery import resume
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        assert tc.get("/api/v1/jobs/job").status_code == 404
    regular(tmp_path)
    resume(tmp_path)
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        job = tc.get("/api/v1/jobs/job").json()
        assert job == dict(job_id="job", state="ROLLED_BACK", kind="upload", error_code="legacy_rollback",
                           doc_id=None, generation_id=None, base_generation_id=None)


def test_wrong_cwd_forged_pipe_and_embedding_environment(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import shutil
    import sys
    base = tmp_path / "source"
    for name in ("api", "scripts"):
        shutil.copytree(Path(__file__).resolve().parents[1] / name, base / name,
                        ignore=shutil.ignore_patterns("__pycache__"))
    (base / ".env").write_text("COMPILE_TRANSACTION_DIR=poison\nEMBEDDING_API_KEY=local\n")
    env = dict(os.environ, PYTHONPATH=str(base), PKB_V2_JOB="fake", PYTHONDONTWRITEBYTECODE="1")
    for key in ("COMPILE_TRANSACTION_DIR", "EMBEDDING_API_KEY"):
        env.pop(key, None)
    code = """
import os
from scripts.embedding_client import EmbeddingClient
assert 'COMPILE_TRANSACTION_DIR' not in os.environ
assert 'EMBEDDING_API_KEY' not in os.environ and EmbeddingClient().api_key == 'local'
assert 'COMPILE_TRANSACTION_DIR' not in os.environ
"""
    subprocess.run([sys.executable,"-B","-c",code],cwd=tmp_path,env=env,check=True,timeout=30)
    before = snapshot(base)
    for cwd in (tmp_path, base):
        result = subprocess.run([sys.executable, "-B", "-X","pkb_compile_start_pipe", "-X","pkb_v2",
                                 "-m","scripts.compile","a"], env=env, cwd=cwd, input=b"1",
                                capture_output=True, timeout=30)
        assert result.returncode != 0
        assert snapshot(base) == before


def test_controlled_v1_worker_with_pipe_and_nested_writes(tmp_path,monkeypatch):
    from test_publish_engine_e2e import install_offline_compiler
    from fastapi.testclient import TestClient
    from api.main import create_app
    import yaml
    install_offline_compiler(tmp_path,monkeypatch)
    for name in ("originals", "raw", "wiki", "meta/relations", "meta/ontology"):
        (tmp_path / name).mkdir(parents=True)
    with TestClient(create_app(base_dir=tmp_path, allow_path_override=True)) as tc:
        result = tc.post("/api/v1/upload", files={"file":("local.txt",b"local offline data")})
        assert result.status_code == 200
        row = result.json()
        assert "job_id" not in row and "generation_id" not in row
        meta = yaml.safe_load((tmp_path / "raw" / (row["doc_id"] + ".meta.yaml")).read_bytes())
        assert meta["status"] == "compiled" and "compile_job_id" not in meta
        assert tc.get("/api/v1/ready").status_code == 200


def test_p6a_runner_isolated_and_warnings_visible(tmp_path, monkeypatch):
    import subprocess
    import tempfile
    from pathlib import Path

    directories, commands = [], []
    original = tempfile.TemporaryDirectory

    def isolated(*, dir, prefix):
        directories.append(dir)
        return original(dir=tmp_path, prefix=prefix)

    def capture(command, **kwargs):
        commands.append(command)
        return 0

    monkeypatch.setattr(tempfile, "TemporaryDirectory", isolated)
    monkeypatch.setattr(subprocess, "call", capture)
    assert _offline_regression() == 0
    assert (Path(directories[0]), "--disable-warnings" in commands[0]) == (Path(tempfile.gettempdir()), False)
