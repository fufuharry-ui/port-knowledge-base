"""RF-03A. Exclusive ownership and read-only admission."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import portalocker
import pytest
import yaml

from api import runtime_guard as guard
from api.compile_transactions import create_prepared_transaction


def snapshot(base):
    return {str(p.relative_to(base)): p.read_bytes() if p.is_file() else None
            for p in base.rglob("*") if ".lock" not in p.name}


@pytest.mark.parametrize("kind", ["api", "txn"])
def test_real_process_contention_and_abrupt_exit(tmp_path, kind):
    assert hasattr(guard, "TxnDirLock")
    cfg = guard.load_compile_runtime_config(tmp_path)
    norm = Path(os.path.normcase(os.path.realpath(str(cfg.transaction_dir))))
    digest = hashlib.sha256(str(norm).encode()).hexdigest()[:32]
    path = (cfg.instance_lock_path if kind == "api" else
            norm.parent / ".port-kb-txn-locks" / f"txn-{digest}.lock")
    lock = (guard.ApiInstanceLock(path) if kind == "api"
            else guard.TxnDirLock(cfg.transaction_dir))
    code = """
import os, sys
from pathlib import Path
from api.runtime_guard import *
c = load_compile_runtime_config(Path(sys.argv[1]))
lock = ApiInstanceLock(c.instance_lock_path) if sys.argv[2]=='api' else TxnDirLock(c.transaction_dir)
lock.acquire()
print("held", flush=True)
input()
os._exit(13)
"""
    with subprocess.Popen([sys.executable, "-c", code, str(tmp_path), kind],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
        try:
            assert p.stdout.readline().strip() == "held"
            with pytest.raises(portalocker.exceptions.LockException):
                lock.acquire()
        finally:
            p.communicate("\n", timeout=15)
        assert p.returncode == 13
    inode = path.stat().st_ino
    with lock:
        assert path.is_file()
    assert path.stat().st_ino == inode


def prepare(base, cfg):
    m = create_prepared_transaction(base_dir=base, config=cfg, kind="recompile",
                                    doc_id="a", previous_meta=None)
    (base / "raw").mkdir(exist_ok=True)
    (base / "raw/a.meta.yaml").write_text(
        yaml.safe_dump(dict(status="compiling", compile_job_id=m.job_id)))
    return m.job_dir / "manifest.yaml"


def binding_module():
    from importlib.util import find_spec
    assert find_spec("api.publish_binding"), "missing S1 classifier"
    from api import publish_binding
    return publish_binding


@pytest.mark.parametrize("cwd", [None, "", ".", "..", " ", "\0", "foo/bar", "C:foo",
                                 "\\foo", "/foo", "foreign", "here", "missing", "wrong_job"])
def test_unbound_external_v1_requires_physical_cwd_and_job(tmp_path, cwd, monkeypatch):
    b = binding_module()
    base = tmp_path / "a"
    base.mkdir()
    other = tmp_path / "b"
    other.mkdir()
    monkeypatch.chdir(base)
    cfg = guard.load_compile_runtime_config(base, {"COMPILE_TRANSACTION_DIR": str(tmp_path / "tx")})
    path = prepare(base, cfg)
    if cwd is not None:
        data = yaml.safe_load(path.read_bytes())
        value = {"foreign": str(other), "here": str(base), "wrong_job": str(base),
                 "missing": str(base / "absent")}.get(cwd, cwd)
        data["process"] = dict(cwd=value, pid=1234, create_time=1, executable="python",
                               command_fingerprint="scripts.compile|a", process_group_id=1234,
                               platform=sys.platform)
        path.write_text(yaml.safe_dump(data))
    if cwd == "wrong_job":
        (base / "raw/a.meta.yaml").write_text("status: compiling\ncompile_job_id: other")
    before = snapshot(tmp_path)
    if cwd == "here":
        assert b.evaluate_library_mode(base, cfg) == "v1"
    else:
        with pytest.raises(b.PublishError, match="foreign_or_unproven_v1_residue"):
            b.evaluate_library_mode(base, cfg)
    assert snapshot(tmp_path) == before


def link_dir(path, destination):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(destination)], check=True)
    else:
        path.symlink_to(destination, target_is_directory=True)


def test_redirected_default_is_not_private(tmp_path):
    b = binding_module()
    cfg = guard.load_compile_runtime_config(tmp_path)
    prepare(tmp_path, cfg)
    assert b.evaluate_library_mode(tmp_path, cfg) == "v1"
    target = tmp_path / "external"
    cfg.transaction_dir.rename(target)
    link_dir(cfg.transaction_dir, target)
    with pytest.raises(b.PublishError, match="foreign_or_unproven"):
        b.evaluate_library_mode(tmp_path, cfg)


@pytest.mark.parametrize("mark", ["meta/published", ".runtime/job-receipts/accepted",
                                  ".runtime/bootstrap-seed-a.yaml", "tx/.cleanup-y/manifest.yaml",
                                  "tx/.staging-y/manifest.yaml", "tx/x/manifest.yaml",
                                  "tx/library-binding.yaml.a.tmp", "tx/junk"])
def test_mixed_residue_preserves_staging(tmp_path, mark):
    b = binding_module()
    cfg = guard.load_compile_runtime_config(tmp_path)
    (cfg.transaction_dir / ".staging-v1").mkdir(parents=True)
    path = tmp_path / mark.replace("tx/", ".runtime/compile-transactions/")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix:
        path.write_text("schema_version: 2")
    else:
        path.mkdir()
    before = snapshot(tmp_path)
    with pytest.raises(b.PublishError):
        b.evaluate_library_mode(tmp_path, cfg)
    assert snapshot(tmp_path) == before


def test_default_logger_only_and_context_restored(tmp_path, monkeypatch):
    from scripts import logger
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger, "global_logger", logger._DEFAULT_GLOBAL_LOGGER)
    custom = logger.ActivityLogger("custom")
    assert not Path("custom").exists()
    with logger.bind_log_directory(tmp_path / "bound"):
        custom.log("one", "custom")
        logger.global_logger.log("two", "bound")
    logger.global_logger.log("three", "cwd")
    for name, word in (("custom", "one"), ("bound", "two"), ("wiki", "three")):
        assert word in (tmp_path / name / "log.md").read_text()


def test_external_v1_copied_library_does_not_inherit_ownership(tmp_path):
    import shutil
    b = binding_module()
    base, copy = tmp_path / "source", tmp_path / "copy"
    base.mkdir()
    cfg = guard.load_compile_runtime_config(base, {"COMPILE_TRANSACTION_DIR": str(tmp_path / "tx")})
    prepare(base, cfg)
    shutil.copytree(base, copy)
    before = snapshot(tmp_path)
    for lib in (base, copy):
        with pytest.raises(b.PublishError, match="foreign_or_unproven_v1_residue"):
            b.evaluate_library_mode(lib, cfg)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("name", [".staging-a", ".cleanup-a"])
def test_external_quarantine_is_never_assumed_private(tmp_path, name):
    b = binding_module()
    cfg = guard.load_compile_runtime_config(tmp_path, {"COMPILE_TRANSACTION_DIR": "external"})
    (cfg.transaction_dir / name).mkdir(parents=True)
    with pytest.raises(b.PublishError, match="foreign_or_unproven_v1_residue"):
        b.evaluate_library_mode(tmp_path, cfg)
    assert (cfg.transaction_dir / name).is_dir()


def test_redirected_transaction_or_lock_into_meta_rejected_before_mkdir(tmp_path):
    protected = tmp_path / "meta"
    protected.mkdir()
    link_dir(tmp_path / "escape", protected)
    with pytest.raises(ValueError):
        guard.load_compile_runtime_config(tmp_path, {"COMPILE_TRANSACTION_DIR": "escape/tx"})
    link_dir(tmp_path / ".port-kb-txn-locks", protected)
    with pytest.raises(ValueError):
        guard.load_compile_runtime_config(tmp_path, {"COMPILE_TRANSACTION_DIR": "tx"})
    assert not list(protected.iterdir())
