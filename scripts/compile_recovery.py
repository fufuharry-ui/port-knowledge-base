"""E005 Task 4: 离线编译事务恢复 CLI(设计 §23)。

子命令(仅以下四个,禁止任何绕过类命令):

    python -m scripts.compile_recovery inspect --base-dir .
    python -m scripts.compile_recovery verify <job_id> --base-dir .
    python -m scripts.compile_recovery recover <job_id> --base-dir .
    python -m scripts.compile_recovery cleanup-terminal --base-dir .

- recover 与 cleanup-terminal 先获取 ApiInstanceLock;
- recover 在锁内重扫全部事务目录: 存在其他活动事务或其他 Manifest
  不可读时拒绝恢复(失败关闭,绝不猜测恢复顺序);
- inspect 与 verify 保持只读,但报告实例锁当前是否被持有;
- 恢复、验证与清理全部复用 api.compile_transactions 的恢复引擎,
  不存在 force-delete / ignore-checksum / skip-process-check /
  mark-resolved / start-api-anyway 等绕过入口;
- 输出只包含 job_id、doc_id、状态与脱敏后的诊断,不打印密钥、
  环境变量值或未脱敏错误。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import portalocker

from api.publish_binding import (
    EXTERNAL, INTENT, LOCAL, PublishError, bootstrap_intent, entries, evaluate_library_mode,
    local_binding, present, require, token, classify_v2_evidence, held_library_lock_scope,
    validate_v2_transaction_dir,
)
from api.publish_store import verify_static
from api.publish_transactions import (
    ManifestV2, load_any_manifest, recover_library, verify_terminal,
)
from api.compile_jobs import sanitize_compile_error
from api.compile_transactions import (
    ACTIVE_STATES,
    ERROR_CODE_INTERRUPTED,
    ManifestIntegrityError,
    cleanup_terminal_transactions,
    find_orphan_compiling_docs,
    list_transaction_dirs,
    load_manifest,
    recover_transaction,
    verify_terminal_transaction,
)
from api.runtime_guard import library_locks, load_compile_runtime_config

SUBCOMMANDS = ("inspect", "verify", "recover", "cleanup-terminal")

_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--base-dir",
        default=".",
        help="知识库根目录(默认当前目录)",
    )
    parser = argparse.ArgumentParser(
        prog="scripts.compile_recovery",
        description="E005 离线编译事务恢复 CLI(无绕过命令)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "inspect", parents=[common],
        help="只读列出事务、孤立 compiling 与实例锁状态",
    )
    verify = subparsers.add_parser(
        "verify", parents=[common],
        help="只读验证指定事务(终态验证,不修改任何文件)",
    )
    verify.add_argument("job_id")
    recover = subparsers.add_parser(
        "recover", parents=[common],
        help="恢复指定非终态事务(先获取实例锁)",
    )
    recover.add_argument("job_id")
    subparsers.add_parser(
        "cleanup-terminal", parents=[common],
        help="验证并清理终态事务(先获取实例锁)",
    )
    return parser


def _api_lock_held(config) -> bool:
    """探测实例锁是否被其他进程持有;锁文件不存在时不创建,保持只读。"""
    path = Path(config.instance_lock_path)
    try:
        with path.open("rb") as handle:
            portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
            portalocker.unlock(handle)
            return False
    except FileNotFoundError:
        return False
    except (OSError, portalocker.exceptions.LockException):
        return True


def _resolve_job_dir(config, job_id: str) -> Path | None:
    if not _JOB_ID_PATTERN.match(job_id):
        return None
    job_dir = Path(config.transaction_dir) / job_id
    return job_dir if job_dir.is_dir() else None


def _cmd_inspect(base_dir: Path, config) -> int:
    exit_code = 0
    job_dirs = list_transaction_dirs(config)
    if not job_dirs:
        print("transactions: none")
    active_doc_ids: set[str] = set()
    for job_dir in job_dirs:
        try:
            manifest = load_manifest(job_dir)
        except ManifestIntegrityError as exc:
            print(
                f"transaction {job_dir.name}: MANIFEST_INTEGRITY_ERROR "
                f"{sanitize_compile_error(exc)}"
            )
            exit_code = 1
            continue
        print(
            f"transaction {manifest.job_id}: state={manifest.state.value} "
            f"kind={manifest.kind.value} doc_id={manifest.doc_id}"
        )
        if manifest.state in ACTIVE_STATES:
            print(f"transaction {manifest.job_id}: ACTIVE, recovery required")
            # R4-P2-2: 携带合法活动事务的 compiling 文档不是孤儿,
            # 从孤立扫描中排除(否则同一文档被重复报告为 ACTIVE + orphan)。
            active_doc_ids.add(manifest.doc_id)
            exit_code = 1
    orphans, unreadable = find_orphan_compiling_docs(
        base_dir, exclude_doc_ids=frozenset(active_doc_ids)
    )
    for doc_id in unreadable:
        print(f"unreadable_doc_meta: {doc_id}")
        exit_code = 1
    for doc_id in orphans:
        print(f"orphan_compiling: {doc_id}")
        exit_code = 1
    return exit_code


def _cmd_verify(base_dir: Path, config, job_id: str) -> int:
    job_dir = _resolve_job_dir(config, job_id)
    if job_dir is None:
        print(f"unknown or unsafe job_id: {sanitize_compile_error(job_id)}")
        return 1
    try:
        manifest = load_manifest(job_dir)
    except ManifestIntegrityError as exc:
        print(
            f"transaction {job_dir.name}: MANIFEST_INTEGRITY_ERROR "
            f"{sanitize_compile_error(exc)}"
        )
        return 1
    if manifest.state in ACTIVE_STATES:
        print(
            f"transaction {manifest.job_id}: state={manifest.state.value} "
            "is active; run recover instead of verify"
        )
        return 1
    report = verify_terminal_transaction(base_dir, manifest)
    if report.ok:
        print(f"transaction {report.job_id}: state={report.state} verified")
        return 0
    print(f"transaction {report.job_id}: state={report.state} verification failed")
    for failure in report.failures:
        print(f"  - {sanitize_compile_error(failure)}")
    return 1


def _cmd_recover(base_dir: Path, config, job_id: str) -> int:
    job_dir = _resolve_job_dir(config, job_id)
    if job_dir is None:
        print(f"unknown or unsafe job_id: {sanitize_compile_error(job_id)}")
        return 1
    other_active = []
    for other_dir in list_transaction_dirs(config):
        other = load_manifest(other_dir)
        if other.state in ACTIVE_STATES and other.job_id != job_id:
            other_active.append(other.job_id)
    if other_active:
        print("refusing to recover: other active transactions: " + ", ".join(other_active))
        return 1
    result = recover_transaction(
        base_dir, config, job_dir, reason_code=ERROR_CODE_INTERRUPTED,
        reason_message="manual offline recovery",
    )
    if result.blocked:
        print(
            f"transaction {result.job_id}: recovery blocked: "
            f"{sanitize_compile_error(result.reason)}"
        )
        return 1
    if result.already_terminal:
        print(f"transaction {result.job_id}: already terminal")
        return 0
    print(f"transaction {result.job_id}: recovered ({result.reason or 'rolled back'})")
    return 0


def _cmd_cleanup_terminal(base_dir: Path, config) -> int:
    report = cleanup_terminal_transactions(base_dir, config)
    for job_id in report.cleaned:
        print(f"cleaned: {job_id}")
    for job_id in report.kept:
        print(f"kept (active): {job_id}")
    for warning in report.warnings:
        print(f"warning: {sanitize_compile_error(warning)}")
    for blocker in report.blockers:
        print(f"blocker: {sanitize_compile_error(blocker)}")
    return 1 if report.blockers else 0


def _readonly(base, cfg, job_id):
    print(f"api_instance_lock_held: {_api_lock_held(cfg)}")
    t = cfg.transaction_dir
    if present(base / INTENT):
        intent = bootstrap_intent(base, t)
        print("bootstrap:", intent["bootstrap_job_id"], intent["phase"])
    if present(base / LOCAL):
        op = local_binding(base).get("rebind_intent")
        if op:
            print("rebind:", op["operation_id"], op["phase"])
    evidence = classify_v2_evidence(base, cfg)
    mode = evidence.mode
    print("library_mode:", mode)
    if mode == "v1":
        return _cmd_verify(base, cfg, job_id) if job_id else _cmd_inspect(base, cfg)
    found = False
    if evidence.staging or evidence.cleanup or evidence.probes:
        print("pending recovery")
        return 1
    for folder in evidence.folders:
        if folder.name == EXTERNAL:
            continue
        if folder.name.startswith(".staging-v2-") and not present(folder / "manifest.yaml"):
            print("bootstrap staging incomplete")
            return 1
        m = load_any_manifest(folder)
        require(isinstance(m, ManifestV2))
        if job_id and job_id != m.job_id:
            continue
        found = True
        print(f"transaction {m.job_id}: schema_version=2 state={m.state} kind={m.kind}")
        if m.state == "COMMITTED" and not m.cleanup_verified:
            print("pending COMMITTED recovery")
        if job_id:
            verify_terminal(base, t, folder, m)
            print("verified")
            return 0
    if mode != "v2_active" or job_id or found:
        return 1
    verify_static(base)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        base = Path(args.base_dir).absolute()
        cfg = load_compile_runtime_config(base)
        job_id = getattr(args, "job_id", None)
        if job_id is not None and not token(job_id):
            print("unsafe job_id")
            return 1
        if args.command in ("inspect", "verify"):
            return _readonly(base, cfg, job_id)
        t = cfg.transaction_dir
        validate_v2_transaction_dir(base, t)
        with library_locks(base, t), held_library_lock_scope(base, t):
            evidence = classify_v2_evidence(base, cfg)
            mode = evidence.mode
            if mode == "v1":
                if job_id:
                    return _cmd_recover(base, cfg, job_id)
                return _cmd_cleanup_terminal(base, cfg)
            if job_id:
                if mode == "v2_initializing":
                    require(bootstrap_intent(base, t)["bootstrap_job_id"] == job_id
                            and not evidence.probes and not entries(cfg.upload_intake_dir)
                            and all(p.name in (job_id, ".staging-v2-" + job_id)
                                    for p in evidence.folders), "wrong_job")
                else:
                    jobs = {load_any_manifest(p).job_id for p in evidence.folders}
                    jobs.update(x["job_id"] for x in (evidence.staging, evidence.cleanup) if x)
                    require(jobs == {job_id} and not evidence.probes
                            and not entries(cfg.upload_intake_dir), "unknown_job")
            print("library_mode:", recover_library(base, cfg, terminal_only=not job_id))
            return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, PublishError) else "lock_config_or_integrity_error"
        print(f"refusing command: {code}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
