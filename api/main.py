import asyncio
import inspect
import json
import logging
import os
import re
from collections.abc import MutableMapping
import threading
from contextlib import asynccontextmanager, contextmanager, redirect_stdout
import io
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import AsyncIterable
from fastapi import Body, FastAPI, Request, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
import yaml

from api.compile_jobs import (
    COMPILE_EXECUTION_LOCK,
    prepare_recompile_transaction,
    run_compile_task,
    sanitize_compile_error,
)
from api.compile_transactions import (
    ERROR_CODE_UNACCEPTED,
    TransactionState,
    list_active_manifests,
    recover_startup,
    recover_transaction,
    transition_manifest,
)
from api.durable_fs import probe_durable_directory
from api.runtime_guard import (
    ApiInstanceLock,
    COMPILE_KEYS,
    TxnDirLock,
    library_locks,
    realpath_norm,
    CompileRuntimeConfig,
    ServiceReadiness,
    load_compile_runtime_config,
)
from api.publish_binding import (
    EXTERNAL, evaluate_library_mode, local_binding,
    require,
)
from api.publish_binding import held_library_lock_scope, validate_v2_transaction_dir, PublishError
from api.publish_reader import PublishedSnapshotReader, active_snapshot, bind_snapshot, bound_stream
from api import publish_engine
from api.publish_transactions import recover_library
import scripts.search as _search_module
from scripts.logger import bind_log_directory
from api.upload_intake import (
    discard_staged_upload,
    prepare_upload_transaction,
    publish_upload_intake,
    stage_upload,
)
from scripts.doc_admin import bind_doc_compile_job, read_doc_meta
from scripts.model_errors import QUOTA_MESSAGE, is_quota_error
from scripts.ingest import PARSERS, IngestParseError, get_file_hash, prepare_ingest
from scripts.search import (
    search, get_llm_client, layer1_filter, layer2_score, layer3_answer,
    layer3_answer_stream, _load_ontology,
)
from scripts.ontology import expand_query_with_ontology, get_entity_neighbors
from scripts.lint import Linter
from scripts.consistency import (
    run_consistency_check, load_contradictions, extract_effective_contradictions,
    audit_context, ConsistencyConflict,
)

logger = logging.getLogger(__name__)

# ─── E005 Task 8:应用运行时与业务门禁原语 ────────────────────────────────────


@dataclass
class AppRuntime:
    """lifespan 启动成功后挂接到 app.state.runtime 的运行时容器。

    resolved_base:lifespan 解析的知识库根;缺省 None 表示按调用时的模块级
    BASE_DIR 解析(测试经 monkeypatch 重绑定模块常量后仍一致)。不得用导入期
    BASE_DIR 快照作默认值——那会在 monkeypatch 之后错误地指向真实仓库。
    """

    config: CompileRuntimeConfig
    readiness: ServiceReadiness
    instance_lock: ApiInstanceLock
    resolved_base: Path | None = None
    txn_dir_lock: TxnDirLock | None = None


def _runtime_base_dir(runtime: AppRuntime) -> Path:
    """事务面向调用的知识库根: 优先 runtime 解析根,缺省回退模块 BASE_DIR。"""
    base = getattr(runtime, "resolved_base", None)
    return Path(base) if base is not None else BASE_DIR


#: 门禁豁免路径(设计 §19):仅 liveness 与 readiness 探针。
GATE_EXEMPT_PATHS = frozenset({"/api/v1/health", "/api/v1/ready"})

#: 门禁响应体:只含稳定错误码,绝不泄露 reason、job、路径或 PID。
RECOVERY_REQUIRED_BODY = {"detail": {"code": "recovery_required"}}


def _current_service_mode(app: FastAPI) -> str:
    """返回粗粒度 service_mode("ready" | "recovery_required")。

    runtime 缺失(lifespan 未运行)时:显式 allow_unmanaged 的测试实例按
    "ready" 处理,其余一律 fail-closed 视为 "recovery_required"。
    """
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        if getattr(app.state, "allow_unmanaged", False):
            return "ready"
        return "recovery_required"
    mode, _reason = runtime.readiness.snapshot()
    return mode


# ─── .env 加载(启动即读,避免 /health 在首次检索前读到空 env) ────────────────
# 复用 scripts 的 os.environ.setdefault 语义:真实 env 优先,.env 不覆盖已设值。
# 用直接路径,不依赖下方 BASE_DIR(其定义在本块之后,此时尚未赋值)。
_JIEBA_READY = False
try:
    _env_file = Path(__file__).resolve().parent.parent / ".env"
    if _env_file.exists():
        for _line in _env_file.read_text(encoding="utf-8").splitlines():
            if "=" in _line and not _line.startswith("#"):
                _k, _v = _line.split("=", 1)
                if _k.strip().upper() not in COMPILE_KEYS:
                    os.environ.setdefault(_k.strip(), _v.strip())
except Exception:
    pass


class _SearchEnvironment(MutableMapping):
    """Follow the current host environment without seeding transaction settings."""

    def __getitem__(self, key):
        return os.environ[key]

    def __setitem__(self, key, value):
        os.environ[key] = value

    def __delitem__(self, key):
        del os.environ[key]

    def __iter__(self):
        return iter(os.environ)

    def __len__(self):
        return len(os.environ)

    def copy(self):
        return os.environ.copy()

    def setdefault(self, key, default=None):
        if key.upper() in COMPILE_KEYS:
            return os.environ.get(key)
        return os.environ.setdefault(key, default)


class _SearchOS:
    def __init__(self):
        self.environ = _SearchEnvironment()

    def __getattr__(self, key):
        return getattr(os, key)


# Keep the original callable (including direct imports and the API mock seam).
# Only this module's os reference is scoped. Never swap or restore process-wide os.environ.
_search_module.os = _SearchOS()


# ─── jieba 预热 (Big-Loop #5, P-4) ───────────────────────────────────────────
# 进程启动即加载分词词典,消除首次检索的冷启动延迟(~1s)。
try:
    import jieba  # noqa: F401
    list(jieba.cut("智慧港口岸桥远控预热"))  # 触发词典加载
    _JIEBA_READY = True
except Exception:
    pass  # jieba 不可用时 BM25 回退到空白分词,不影响启动

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent.parent
WIKI_DIR = BASE_DIR / "wiki"
RAW_DIR = BASE_DIR / "raw"
INDEX_FILE = WIKI_DIR / "index.yaml"
META_DIR = BASE_DIR / "meta"
ORIGINALS_DIR = BASE_DIR / "originals"

# 编译调度串行点:_schedule_compile 的 读/判 → 置 compiling → add_task 临界区。
COMPILE_SCHEDULE_LOCK = threading.Lock()

# ─── Helpers ──────────────────────────────────────────────────────────────────

def _load_index() -> dict:
    if active_snapshot():
        return active_snapshot().index
    if INDEX_FILE.exists():
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {"documents": []}
    return {"documents": []}


def _enrich_doc_status(docs: list[dict]) -> list[dict]:
    """用每篇 .meta.yaml 的权威 status 填充 index 条目(UX 修复)。

    背景:compile.py 只更新 raw/{doc_id}.meta.yaml 的 status(raw→compiled),
    但 wiki/index.yaml 条目的 status 字段不同步(常滞留 None)。仪表盘据此
    统计"已编译"数,会误显示 0。这里在 /wiki/index 返回时即时用 .meta.yaml
    的权威值覆盖,不改 compile.py 核心,也不写回 index.yaml(只读合并)。
    """
    for doc in docs:
        doc_id = doc.get("id")
        if not doc_id:
            continue
        meta_path = RAW_DIR / f"{doc_id}.meta.yaml"
        try:
            if meta_path.exists():
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = yaml.safe_load(f) or {}
                if meta.get("status"):
                    doc["status"] = meta["status"]
        except Exception:
            pass  # 单篇 meta 读取失败不影响整体
    return docs


def _load_document_catalog() -> list[dict]:
    """管理端 catalog:compiled index + raw meta 合并投影。

    供 /wiki/index、/docs、/docs/{id} 使用,让 raw/compiling 文档也立即可见
    (CAP-PROGRESS)。搜索与 /qa 继续用 _load_index()(只读 compiled),不污染候选。
    compiled index 条目被 raw meta 的权威字段(title/status/file_hash/...)覆盖。
    """
    if active_snapshot():
        return active_snapshot().catalog()
    compiled = _load_index().get("documents", [])
    by_id = {doc["id"]: dict(doc) for doc in compiled if doc.get("id")}
    # E004-FIX-02:error_message 是后端诊断字段,公共 catalog 一律不投影;
    # 旧 index 中可能残留的该字段同样剥除,只保留稳定 error_code。
    for doc in by_id.values():
        doc.pop("error_message", None)

    for meta_path in sorted(RAW_DIR.glob("*.meta.yaml")):
        try:
            meta = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        doc_id = meta.get("id")
        if not doc_id:
            continue
        doc = by_id.setdefault(doc_id, {"id": doc_id, "abstract_short": "", "ontology_terms": []})
        for key in ("title", "status", "source_type", "file_hash", "char_count",
                    "language", "ingested_at", "error_code"):
            if key in meta:
                doc[key] = meta[key]

    return sorted(by_id.values(), key=lambda d: d.get("ingested_at", ""), reverse=True)


def _find_duplicate_doc(file_hash: str) -> dict | None:
    """按 file_hash 查既有文档(跨 compiled+raw),命中即跳过,避免幽灵任务。"""
    for doc in _load_document_catalog():
        if doc.get("file_hash") == file_hash:
            return doc
    return None


def _safe_upload_name(filename: str | None) -> str:
    """只取 basename(剥离路径分量),并校验扩展名在 PARSERS 内,否则 422。

    multipart 文件名可能携带 Windows 客户端路径(C:\\fakepath\\x.pdf);
    POSIX 宿主上 Path.name 不把反斜杠当分隔符,必须先经 PureWindowsPath
    归一(其同时识别 \\ 与 /),保证唯一性检查、staging 与响应构造使用
    同一安全名。
    """
    supplied = filename or ""
    safe = Path(PureWindowsPath(supplied).name).name
    suffix = Path(safe).suffix.lower()
    if not safe or suffix not in PARSERS:
        raise HTTPException(status_code=422, detail=f"不支持的文件格式 '{suffix or supplied}'")
    return safe


def _unique_original_path(filename: str) -> Path:
    """originals/ 内避免重名:同名时追加 _2/_3/..."""
    candidate = ORIGINALS_DIR / filename
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    sequence = 2
    while True:
        candidate = ORIGINALS_DIR / f"{stem}_{sequence}{suffix}"
        if not candidate.exists():
            return candidate
        sequence += 1


# ─── E005 Task 10:R8 上传崩溃窗口注入边界(设计 §24.6)────────────────────────
# 生产路径一律为 no-op;崩溃恢复测试经 monkeypatch 在命名边界注入退出,
# 绝不使用生产环境开关。窗口 4/5 位于 intake 发布内部,命名边界是
# api.upload_intake 的 durable_write_bytes / durable_write_yaml(测试包装后
# 在 raw text / raw meta 目标边界抛出专用崩溃异常)。


def _r8_boundary_after_intake_stage(staged) -> None:
    """R8 窗口 1(after_intake_stage):intake staging 写入后、prepare_ingest 前。"""


def _r8_boundary_after_prepare_ingest(prepared) -> None:
    """R8 窗口 2(after_prepare_ingest):候选 raw/meta 生成后、PREPARED 发布前。"""


def _r8_boundary_after_prepared_manifest(manifest) -> None:
    """R8 窗口 3(after_prepared_manifest):PREPARED 发布后、业务文件发布前。"""


def _r8_boundary_after_scheduled(manifest) -> None:
    """R8 窗口 6(after_scheduled):SCHEDULED 持久迁移后、add_task 前。"""


def _endpoint_runtime(request: Request) -> AppRuntime | None:
    """解析当前请求所属 app 的运行时;缺失时返回 None(调用方 fail-closed)。

    config/readiness 的唯一来源是 app.state.runtime(由 lifespan 挂接);
    绝不另行构造 ServiceReadiness,避免第二 readiness 来源。
    """
    return getattr(request.app.state, "runtime", None)


def _list_active_manifests_guarded(runtime: AppRuntime) -> list:
    """枚举活动事务;扫描失败即无法证明无活动事务,失败关闭并进入门禁。"""
    try:
        return list_active_manifests(runtime.config)
    except Exception as exc:
        logger.error("active transaction scan failed: %s", exc)
        runtime.readiness.mark_recovery_required("transaction_scan_failed")
        raise HTTPException(
            status_code=503, detail={"code": "recovery_required"}
        ) from None


def _rollback_unaccepted_transaction(
    runtime: AppRuntime,
    manifest,
    *,
    reason_code: str,
    reason_message: str,
) -> bool:
    """请求未被接受时经恢复库回滚事务(设计 §11);返回 False 表示一致性
    无法证明(失败关闭:readiness 已进入 recovery_required)。

    重编译与上传共用:恢复库按事务 kind 处理——重编译把 meta 字节级恢复为
    绑定前快照(绝不制造 error 终态);上传按 journal/published_intake 精确
    撤销本轮发布的 original/raw(绝不保留孤儿 doc)。"""
    try:
        result = recover_transaction(
            _runtime_base_dir(runtime),
            runtime.config,
            manifest.job_dir,
            reason_code=reason_code,
            reason_message=reason_message,
        )
    except Exception as exc:
        logger.error(
            "compile transaction rollback raised for job %s: %s",
            manifest.job_id, exc,
        )
        runtime.readiness.mark_recovery_required("rollback_failed")
        return False
    if result.blocked:
        logger.error(
            "compile transaction rollback blocked for job %s: %s",
            manifest.job_id, result.reason,
        )
        runtime.readiness.mark_recovery_required(
            sanitize_compile_error(result.reason or "rollback_failed")
        )
        return False
    return True


def _locked_v1_worker(job_id, base, config, readiness):
    with held_library_lock_scope(base, config.transaction_dir):
        run_compile_task(job_id, base, config, readiness)


def _schedule_compile(
    background_tasks: BackgroundTasks, doc_id: str, runtime: AppRuntime | None
) -> None:
    """统一编译调度入口(/upload、/ingest、/docs/{id}/recompile 共用)。

    E005 Task 9:调度迁移为持久化事务(设计 §11)。COMPILE_SCHEDULE_LOCK 覆盖
    readiness 校验 → 活动事务检查 → PREPARED 准备 → meta 绑定 → SCHEDULED
    持久迁移 → add_task 整个临界区:并发请求中恰一个能进入编译,其余得 409。
    Codex R4-P2-1:活动事务检查之后还须非阻塞持有 COMPILE_EXECUTION_LOCK
    (锁序 SCHEDULE → EXECUTION,与删除路径一致)——无活动事务时后台线程
    可能正处于终态验证/清理窗口,此时绑定 meta 会被旧验证器误判为损坏。
    请求只有在事务正式发布、meta 绑定、Manifest 持久化 SCHEDULED 且后台任务
    登记完成后才被接受;准备/绑定/登记失败时请求线程立即经恢复库回滚,
    绝不留下活动事务或半绑定 meta。detail 只含稳定错误码,不泄露内部技术细节。
    runtime 缺失时 fail-closed(生产路径门禁已 503,此处兜底直接调用)。
    """
    if runtime is None:
        logger.error("schedule compile for %s rejected: runtime absent", doc_id)
        raise HTTPException(status_code=503, detail={"code": "recovery_required"})
    config = runtime.config
    readiness = runtime.readiness
    base = _runtime_base_dir(runtime)
    with COMPILE_SCHEDULE_LOCK:
        try:
            readiness.require_ready()
        except RuntimeError:
            raise HTTPException(
                status_code=503, detail={"code": "recovery_required"}
            ) from None
        active = _list_active_manifests_guarded(runtime)
        if active:
            same_doc = any(manifest.doc_id == doc_id for manifest in active)
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "compile_in_progress" if same_doc else "knowledge_base_busy"
                },
            )
        # Codex R4-P2-1: 无活动事务时仍可能处于后台终态验证/清理窗口
        # (执行锁被 run_compile_task 持有);此时绑定同文档 meta 会让旧
        # 验证器把合法新状态误判为损坏而永久 recovery_required。活动检查
        # 之后非阻塞获取执行锁并持有到 add_task 返回(锁序恒为
        # SCHEDULE → EXECUTION,与删除路径一致);被占用即 409 busy——
        # 无活动事务却持锁的唯一场景正是该清理窗口。
        if not COMPILE_EXECUTION_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail={"code": "knowledge_base_busy"},
            )
        try:
            meta = read_doc_meta(doc_id, base_dir=base)
            if meta is None:
                raise HTTPException(status_code=404, detail="Document metadata not found")
            if meta.get("status") == "compiling":
                raise HTTPException(
                    status_code=409, detail={"code": "compile_in_progress"}
                )
            try:
                manifest = prepare_recompile_transaction(doc_id, base, config)
            except Exception as exc:
                logger.error(
                    "compile transaction preparation failed for %s: %s", doc_id, exc
                )
                raise HTTPException(
                    status_code=503, detail={"code": "compile_transaction_unavailable"}
                ) from None

            scheduled_at = datetime.now(timezone.utc)
            deadline = scheduled_at + timedelta(seconds=manifest.timeout_seconds)
            bound = False
            try:
                bound = bind_doc_compile_job(
                    doc_id,
                    manifest.job_id,
                    scheduled_at.isoformat(),
                    deadline.isoformat(),
                    base_dir=base,
                )
            except Exception as exc:
                logger.error(
                    "compile binding raised for %s (job %s): %s",
                    doc_id, manifest.job_id, exc,
                )
            if bound:
                try:
                    manifest = transition_manifest(
                        manifest.job_dir,
                        expected=TransactionState.PREPARED,
                        target=TransactionState.SCHEDULED,
                        scheduled_at=scheduled_at.isoformat(),
                    )
                except Exception as exc:
                    logger.error(
                        "SCHEDULED transition failed for job %s: %s",
                        manifest.job_id, exc,
                    )
                    # bind 已生效但请求未被接受:回滚恢复绑定前 meta(绝不制造
                    # error 终态);响应恒为 503——回滚后无任何编译在进行,
                    # 不得按绑定中的 meta 报 409(评审修复)。
                    if not _rollback_unaccepted_transaction(
                        runtime,
                        manifest,
                        reason_code=ERROR_CODE_UNACCEPTED,
                        reason_message=(
                            f"schedule transition failed before acceptance: {exc}"
                        ),
                    ):
                        raise HTTPException(
                            status_code=503, detail={"code": "recovery_required"}
                        ) from None
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    ) from None
            else:
                logger.error(
                    "compile binding refused for %s (job %s)", doc_id, manifest.job_id
                )
                # 先按绑定前 meta 分类响应码,再回滚(回滚可能改写 meta)。
                meta_after = read_doc_meta(doc_id, base_dir=base)
                status_after = (
                    meta_after.get("status") if isinstance(meta_after, dict) else None
                )
                if not _rollback_unaccepted_transaction(
                    runtime,
                    manifest,
                    reason_code=ERROR_CODE_UNACCEPTED,
                    reason_message="doc binding refused before acceptance",
                ):
                    raise HTTPException(
                        status_code=503, detail={"code": "recovery_required"}
                    )
                if meta_after is None:
                    raise HTTPException(
                        status_code=404, detail="Document metadata not found"
                    )
                if status_after == "compiling":
                    raise HTTPException(
                        status_code=409, detail={"code": "compile_in_progress"}
                    )
                raise HTTPException(
                    status_code=503, detail={"code": "compile_transaction_unavailable"}
                )
            try:
                background_tasks.add_task(
                    _locked_v1_worker if runtime.txn_dir_lock else run_compile_task,
                    manifest.job_id, base, config, readiness
                )
            except Exception as exc:
                logger.error(
                    "background task registration failed for job %s: %s",
                    manifest.job_id, exc,
                )
                # add_task 失败 = 请求未被接受:立即回滚并恢复绑定前 meta,
                # 绝不留下 SCHEDULED 事务或制造的 error 终态(设计 §11)。
                if not _rollback_unaccepted_transaction(
                    runtime,
                    manifest,
                    reason_code=ERROR_CODE_UNACCEPTED,
                    reason_message=f"background task registration failed: {exc}",
                ):
                    raise HTTPException(
                        status_code=503, detail={"code": "recovery_required"}
                    ) from None
                raise HTTPException(
                    status_code=503, detail={"code": "compile_transaction_unavailable"}
                ) from None
        finally:
            COMPILE_EXECUTION_LOCK.release()


def _accept_upload(
    background_tasks: BackgroundTasks, file: UploadFile, runtime: AppRuntime | None
) -> dict:
    """权威上传契约(E005 Task 10 两阶段事务化,设计 §12.3/§12.4)。

    全流程在 COMPILE_SCHEDULE_LOCK 内直到 Manifest 持久迁移 SCHEDULED 且
    add_task 返回:

        readiness 校验(503 recovery_required)
        → 活动事务检查(409 knowledge_base_busy,业务目录不变)
        → 锁内选定无冲突原始文件名并 stage_upload 到 intake staging
        → file_hash 去重(命中返回 skipped 合同,不建事务,丢弃 staging)
        → prepare_ingest 纯准备(空文本/解析失败 422,无任何业务写入)
        → prepare_upload_transaction 发布 PREPARED(kind=UPLOAD)
        → publish_upload_intake 按 journal 原子发布 original/raw text/raw meta
        → bind_doc_compile_job 绑定 compiling + job 字段
        → PREPARED→SCHEDULED 持久迁移
        → add_task(run_compile_task, job_id, BASE_DIR, config, readiness)

    PREPARED 之后任何失败都经同一恢复库回滚(_rollback_unaccepted_transaction):
    上传未接受即本轮发布完全撤销,绝不保留孤儿 doc 或制造的 error 终态。
    成功响应形状与去重响应形状保持不变,绝不返回 job_id。

    intake staging 所有权:请求线程自 stage_upload 起持有 staging;
    publish_upload_intake 成功返回后,字节已耐久发布到三项业务目标、
    journal 与 Manifest(published=True)成为唯一恢复依据,staging 立即被
    请求线程丢弃;此前任何退出(去重/422/准备或发布失败/异常)由 finally
    丢弃未接受的 staging;进程真实崩溃时由 recover_startup 的
    .staging-* 清理兜底。staging 绝不参与回滚判定。

    Codex R4-P2-1 曾注记上传无需执行锁——该推理只覆盖验证器内容检查
    (上传只发布新文档文件)。Codex R5-P2-1:旧任务的终态验证器(持有
    COMPILE_EXECUTION_LOCK)仍可能在接受窗口内把 readiness 翻转为
    recovery_required,使上传在门禁失效后继续发布并入队一个本应运行的
    SCHEDULED 任务。因此上传与 _schedule_compile 同模式:活动事务检查后
    非阻塞持有执行锁直到 add_task 返回(锁序 SCHEDULE → EXECUTION)。
    释放执行锁到后台任务获取之间不会有 readiness 翻转:运行时只有执行
    锁持有者(run_compile_task 路径)会翻转 readiness,而此时已存在
    本事务的 SCHEDULED 活动 Manifest,任何新调度/删除请求都会先被
    409 拒绝,绝不进入翻转路径。
    """
    if runtime is None:
        logger.error("upload rejected: runtime absent")
        raise HTTPException(status_code=503, detail={"code": "recovery_required"})
    safe_name = _safe_upload_name(file.filename)
    config = runtime.config
    readiness = runtime.readiness
    base = _runtime_base_dir(runtime)
    staged = None
    with COMPILE_SCHEDULE_LOCK:
        try:
            try:
                readiness.require_ready()
            except RuntimeError:
                raise HTTPException(
                    status_code=503, detail={"code": "recovery_required"}
                ) from None
            active = _list_active_manifests_guarded(runtime)
            if active:
                raise HTTPException(
                    status_code=409, detail={"code": "knowledge_base_busy"}
                )
            # Codex R5-P2-1: 与 _schedule_compile 同模式——无活动事务时后台
            # 终态验证器可能持有执行锁并随时翻转 readiness;非阻塞获取执行锁
            # 并持有到 add_task 返回(锁序 SCHEDULE → EXECUTION),被占用即
            # 409 busy,绝不发布业务文件、绝不离队任务。
            if not COMPILE_EXECUTION_LOCK.acquire(blocking=False):
                raise HTTPException(
                    status_code=409, detail={"code": "knowledge_base_busy"}
                )
            try:
                # 唯一命名必须在锁内:同名上传串行,绝不覆盖既有 original。
                final_name = _unique_original_path(safe_name).name
                staged = stage_upload(file, config, safe_name=final_name)
                _r8_boundary_after_intake_stage(staged)
                duplicate = _find_duplicate_doc(get_file_hash(staged.staged_file))
                if duplicate:
                    return {
                        "status": "skipped",
                        "skipped": True,
                        "doc_id": duplicate["id"],
                        "filename": file.filename,
                        "message": "文件已存在，已跳过",
                    }
                try:
                    prepared = prepare_ingest(
                        staged.staged_file,
                        base_dir=base,
                        existing_doc_ids={
                            doc["id"]
                            for doc in _load_document_catalog()
                            if doc.get("id")
                        },
                    )
                except IngestParseError as exc:
                    logger.warning(
                        "upload parse failed for %s: %s", safe_name, exc.original
                    )
                    raise HTTPException(
                        status_code=422, detail="文件无法解析或内容为空"
                    ) from None
                if not prepared.text_bytes.strip():
                    raise HTTPException(
                        status_code=422, detail="文件无法解析或内容为空"
                    )
                _r8_boundary_after_prepare_ingest(prepared)
                try:
                    manifest = prepare_upload_transaction(
                        staged, prepared, base, config
                    )
                except Exception as exc:
                    logger.error(
                        "upload transaction preparation failed for %s: %s",
                        safe_name, exc,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    ) from None
                _r8_boundary_after_prepared_manifest(manifest)
                try:
                    publish_upload_intake(manifest, staged, prepared, base)
                except Exception as exc:
                    logger.error(
                        "upload intake publish failed for job %s: %s",
                        manifest.job_id, exc,
                    )
                    if not _rollback_unaccepted_transaction(
                        runtime,
                        manifest,
                        reason_code=ERROR_CODE_UNACCEPTED,
                        reason_message=f"upload intake publish failed: {exc}",
                    ):
                        raise HTTPException(
                            status_code=503, detail={"code": "recovery_required"}
                        ) from None
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    ) from None
                # 字节已耐久发布、journal 完整、published=True:staging 立即丢弃,
                # 恢复依据转为 journal + Manifest。
                discard_staged_upload(staged)
                staged = None

                scheduled_at = datetime.now(timezone.utc)
                deadline = scheduled_at + timedelta(seconds=manifest.timeout_seconds)
                bound = False
                try:
                    bound = bind_doc_compile_job(
                        prepared.doc_id,
                        manifest.job_id,
                        scheduled_at.isoformat(),
                        deadline.isoformat(),
                        base_dir=base,
                    )
                except Exception as exc:
                    logger.error(
                        "upload binding raised for %s (job %s): %s",
                        prepared.doc_id, manifest.job_id, exc,
                    )
                if not bound:
                    logger.error(
                        "upload binding refused for %s (job %s)",
                        prepared.doc_id, manifest.job_id,
                    )
                    if not _rollback_unaccepted_transaction(
                        runtime,
                        manifest,
                        reason_code=ERROR_CODE_UNACCEPTED,
                        reason_message="upload doc binding failed before acceptance",
                    ):
                        raise HTTPException(
                            status_code=503, detail={"code": "recovery_required"}
                        )
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    )
                try:
                    manifest = transition_manifest(
                        manifest.job_dir,
                        expected=TransactionState.PREPARED,
                        target=TransactionState.SCHEDULED,
                        scheduled_at=scheduled_at.isoformat(),
                    )
                except Exception as exc:
                    logger.error(
                        "SCHEDULED transition failed for upload job %s: %s",
                        manifest.job_id, exc,
                    )
                    if not _rollback_unaccepted_transaction(
                        runtime,
                        manifest,
                        reason_code=ERROR_CODE_UNACCEPTED,
                        reason_message=(
                            f"upload schedule transition failed before acceptance: {exc}"
                        ),
                    ):
                        raise HTTPException(
                            status_code=503, detail={"code": "recovery_required"}
                        ) from None
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    ) from None
                _r8_boundary_after_scheduled(manifest)
                try:
                    background_tasks.add_task(
                        _locked_v1_worker if runtime.txn_dir_lock else run_compile_task,
                    manifest.job_id, base, config, readiness
                    )
                except Exception as exc:
                    logger.error(
                        "background task registration failed for upload job %s: %s",
                        manifest.job_id, exc,
                    )
                    # add_task 失败 = 请求未被接受:本轮上传发布完全撤销,
                    # 绝不留下 SCHEDULED 事务或孤儿 doc(设计 §11/§12.4)。
                    if not _rollback_unaccepted_transaction(
                        runtime,
                        manifest,
                        reason_code=ERROR_CODE_UNACCEPTED,
                        reason_message=f"background task registration failed: {exc}",
                    ):
                        raise HTTPException(
                            status_code=503, detail={"code": "recovery_required"}
                        ) from None
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "compile_transaction_unavailable"},
                    ) from None
                return {
                    "status": "processing",
                    "skipped": False,
                    "doc_id": prepared.doc_id,
                    "filename": final_name,
                    "message": "摄入成功，后台自动编译中...",
                }
            finally:
                COMPILE_EXECUTION_LOCK.release()
        finally:
            if staged is not None:
                discard_staged_upload(staged)

# ─── Pydantic Models ──────────────────────────────────────────────────────────

class SearchQuery(BaseModel):
    query: str
    stream: bool = False

class QAQuery(BaseModel):
    query: str
    # Big-Loop #8: 多轮对话历史。每条 {role:'user'|'assistant', content:str}。
    # 后端注入 Layer3 prompt,让 LLM 解析追问代词。默认空 → 单轮(向后兼容)。
    history: list[dict] = []

# ─── GET /api/v1/health (落地增强:部署健康检查) ─────────────────────────────

async def health(request: Request):
    """运维健康检查(liveness)。返回服务状态 + 关键依赖可用性(部署监控用)。

    设计:只读、快速、不调 LLM、不抛异常(即使部分依赖缺失也返回 200 + 如实字段)。
    E005 Task 8:追加 ready 布尔与粗粒度 service_mode;不暴露 reason、job、
    路径或 PID(设计 §19)。liveness 永远 200,不受业务门禁影响。
    """
    # 快照预检本身可能触发门禁，此后再读取就绪状态。
    runtime = _endpoint_runtime(request)
    snap = None
    try:
        snap = _request_snapshot(runtime)
        index = snap.index if snap is not None else _load_index()
        doc_count = len(index.get("documents", []))
    except Exception:
        doc_count = 0
    service_mode = _current_service_mode(request.app)
    total_docs = doc_count
    if snap is not None:
        total_docs = sum(1 for s in snap.documents.values() if s.get("status") != "deleted")
    elif runtime is not None and service_mode == "ready":
        try:
            total_docs = len(_load_document_catalog())
        except Exception:
            total_docs = doc_count

    # LLM 是否配置(不检查有效性,只看 Key 是否存在)
    llm_configured = bool(os.environ.get("OPENAI_API_KEY", "").strip())

    # jieba 是否就绪(用预热时设的标志,比探测内部属性可靠)
    jieba_loaded = _JIEBA_READY

    # 本体是否加载
    ontology_loaded = False
    try:
        from scripts.search import GLOBAL_ONTOLOGY_FILE
        ontology_loaded = bool(snap) or (not getattr(getattr(runtime, "txn_dir_lock", None),
            "library_id", None) and GLOBAL_ONTOLOGY_FILE.exists())
    except Exception:
        ontology_loaded = False

    return {
        "status": "ok",
        "doc_count": doc_count,
        "searchable_doc_count": doc_count,
        "total_docs": total_docs,
        "llm_configured": llm_configured,
        "jieba_loaded": jieba_loaded,
        "ontology_loaded": ontology_loaded,
        "ready": service_mode == "ready",
        "service_mode": service_mode,
        "version": request.app.version,
    }


# ─── GET /api/v1/ready (E005 Task 8:readiness 探针) ─────────────────────────

async def ready(request: Request):
    """readiness 探针:ready 时 200 {"status": "ready"};门禁时 503(安全响应体)。"""
    if _current_service_mode(request.app) == "ready":
        return {"status": "ready"}
    return JSONResponse(status_code=503, content={"status": "not_ready"})


# ─── GET /api/v1/wiki/index ───────────────────────────────────────────────────

async def wiki_index():
    """Return the full wiki document catalog (compiled + raw) as JSON.

    CAP-PROGRESS:用 _load_document_catalog 让 raw/compiling 文档立即可见,
    而非等编译完成。搜索/QA 继续走 _load_index()(只 compiled),不污染候选。
    """
    if active_snapshot():
        return active_snapshot().wiki_index()
    docs = _load_document_catalog()
    return {"total_docs": len(docs), "documents": docs}

# ─── GET /api/v1/graph ───────────────────────────────────────────────────────

async def graph_data():
    """Build nodes and edges from index and the knowledge graph.

    Big-Loop #1 修正:旧实现读 per-doc 文件取 rel.get('source')/'target'),
    但 per-doc 关系实际字段是 target_doc_id 且无 source;又读 KG 的 relations
    键,但 KG 实际键是 edges → 实际返回 0 条边,前端图谱无连线。改为以
    knowledge_graph.yaml(权威汇总)的 edges 为准。
    """
    index = _load_index()
    docs = index.get("documents", [])

    nodes = [{"id": d["id"], "title": d.get("title", d["id"])} for d in docs]
    edges = []

    kg_file = META_DIR / "relations" / "knowledge_graph.yaml"
    if active_snapshot():
        return active_snapshot().graph()
    elif kg_file.exists():
        try:
            with open(kg_file, "r", encoding="utf-8") as f:
                kg = yaml.safe_load(f) or {}
            for e in kg.get("edges", []):
                src = e.get("source")
                tgt = e.get("target")
                if src and tgt:
                    edges.append({
                        "source": src,
                        "target": tgt,
                        "type": e.get("type", "relates_to"),
                        "confidence": e.get("confidence"),
                    })
        except Exception:
            pass

    # Deduplicate edges
    seen = set()
    unique_edges = []
    for e in edges:
        key = (e["source"], e["target"], e["type"])
        if key not in seen:
            seen.add(key)
            unique_edges.append(e)

    return {"nodes": nodes, "edges": unique_edges}


async def ontology_data():
    """Return the global ontology tree (供前端本体视图;Big-Loop #1 新增)。"""
    ont_file = META_DIR / "ontology" / "global_ontology.yaml"
    snap = active_snapshot()
    if snap:
        return {**snap.ontology, "last_updated": snap.ontology.get("last_updated"),
                "generation_id": snap.row["generation_id"]}
    if not ont_file.exists():
        return {"ontology_tree": [], "total_nodes": 0, "last_updated": None}
    with open(ont_file, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {
        "ontology_tree": data.get("ontology_tree", []),
        "total_nodes": data.get("total_nodes", 0),
        "last_updated": data.get("last_updated"),
    }


async def entity_graph(term: str = "", depth: int = 1):
    """返回某术语的实体级邻居(Big-Loop #2 新增,供前端实体图谱查询)。

    ?term=5G专网&depth=2 → 返回该术语在 entity_relations.yaml 中的多跳邻居 + 相关边。
    """
    ent_file = META_DIR / "ontology" / "entity_relations.yaml"
    edges = []
    if active_snapshot():
        edges = active_snapshot().entity["edges"]
    elif ent_file.exists():
        try:
            with open(ent_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            edges = data.get("edges", [])
        except Exception:
            edges = []

    from scripts.ontology import get_entity_neighbors
    neighbors = get_entity_neighbors(term, edges, depth=depth) if term else []
    # 只返回与该 term 相关的边(邻居 + 自身)
    relevant = set(neighbors) | ({term} if term else set())
    related_edges = [e for e in edges
                     if e.get("source") in relevant or e.get("target") in relevant]
    return {"term": term, "depth": depth, "neighbors": neighbors,
            "edges": related_edges, "total_edges": len(edges)}

# ─── GET /api/v1/docs ────────────────────────────────────────────────────────

async def list_docs():
    docs = _load_document_catalog()
    return {"documents": docs, "total": len(docs)}

# ─── GET /api/v1/docs/{doc_id} ───────────────────────────────────────────────

async def get_doc(doc_id: str):
    for doc in _load_document_catalog():
        if doc["id"] == doc_id:
            if active_snapshot():
                return dict(doc, generation_id=active_snapshot().row["generation_id"])
            return doc
    raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")


# ─── 文档管理:删除 + 重编译(Loop #10)─────────────────────────────────────────

def _remove_doc_exclusively(doc_id: str, runtime: AppRuntime | None) -> dict:
    """删除与完整编译事务互斥(E004-FIX-02 + E005 Task 9)。

    锁顺序恒为 COMPILE_SCHEDULE_LOCK → COMPILE_EXECUTION_LOCK(非阻塞),与
    _schedule_compile(仅调度锁)、run_compile_task(仅执行锁)不构成循环等待。
    执行锁被占用说明有编译事务(快照/编译/回滚)在执行:删除必须立即 409,
    不得阻塞等待数分钟,否则失败回滚或成功发布都可能复活已删除的共享引用。
    存在任一活动 Manifest(PREPARED/SCHEDULED/RUNNING/ROLLBACKING)同样拒绝
    ——同文档 409 compile_in_progress,其他文档 409 knowledge_base_busy——
    封住调度窗口与恢复窗口。runtime 缺失时 fail-closed(生产路径门禁已 503)。
    Codex R3 P2-2:锁内必须重检 readiness——门禁通过与锁获取之间后台编译
    线程可能已把 readiness 翻转为 recovery_required,此时删除会改写正是
    验证失败来源的产物(TOCTOU);与 _schedule_compile 同一模式 fail-closed。
    """
    if runtime is None:
        logger.error("delete %s rejected: runtime absent", doc_id)
        raise HTTPException(status_code=503, detail={"code": "recovery_required"})
    with COMPILE_SCHEDULE_LOCK:
        if not COMPILE_EXECUTION_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail={"code": "knowledge_base_busy"},
            )
        try:
            try:
                runtime.readiness.require_ready()
            except RuntimeError:
                raise HTTPException(
                    status_code=503, detail={"code": "recovery_required"}
                ) from None
            active = _list_active_manifests_guarded(runtime)
            if active:
                same_doc = any(manifest.doc_id == doc_id for manifest in active)
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": (
                            "compile_in_progress" if same_doc else "knowledge_base_busy"
                        )
                    },
                )
            base = _runtime_base_dir(runtime)
            meta = read_doc_meta(doc_id, base_dir=base)
            if meta and meta.get("status") == "compiling":
                raise HTTPException(
                    status_code=409,
                    detail={"code": "compile_in_progress"},
                )
            from scripts.doc_admin import remove_doc
            return remove_doc(doc_id, base_dir=base)
        finally:
            COMPILE_EXECUTION_LOCK.release()


async def delete_doc(request: Request, doc_id: str):
    """删除文档 + 全部产物 + 清理 index/KG/entity_relations 引用。

    此前知识库只能追加无法维护——上传错文档/编译失败时无法清理。
    E004-FIX-02:经 _remove_doc_exclusively 与编译事务互斥;编译进行中
    返回 409(knowledge_base_busy / compile_in_progress),不阻塞等待。
    E005 Task 9:任一活动 Manifest 期间删除一律 409。
    """
    if active_snapshot():
        return await asyncio.to_thread(publish_engine.submit, _endpoint_runtime(request),
            active_snapshot().base, COMPILE_SCHEDULE_LOCK, "delete", doc=doc_id)
    summary = _remove_doc_exclusively(doc_id, _endpoint_runtime(request))
    if not summary.get("removed"):
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")
    return {"status": "deleted", **summary}


async def recompile_doc_endpoint(
    request: Request, doc_id: str, background_tasks: BackgroundTasks
):
    """重编译既有文档(error 文档重试用)。

    E005 Task 9:_schedule_compile 经持久化事务调度(PREPARED → 绑定 →
    SCHEDULED → add_task);同文档活动事务 → 409 compile_in_progress,其他
    文档活动事务 → 409 knowledge_base_busy,事务准备失败 → 503
    compile_transaction_unavailable,meta 缺失 → 404。响应形状保持不变,
    绝不返回 job_id。
    """
    if active_snapshot():
        return await asyncio.to_thread(publish_engine.submit, _endpoint_runtime(request),
            active_snapshot().base, COMPILE_SCHEDULE_LOCK, "recompile", doc=doc_id, tasks=background_tasks)
    _schedule_compile(background_tasks, doc_id, _endpoint_runtime(request))
    return {"status": "recompiling", "doc_id": doc_id}

# ─── GET / POST /api/v1/docs/{doc_id}/versions ──────────────────────────────

async def get_versions(doc_id: str):
    snap = active_snapshot()
    if not snap or doc_id not in snap.metadata:
        raise HTTPException(404, detail="document_missing")
    return snap.versions(doc_id)


async def upload_version(doc_id: str, request: Request, background_tasks: BackgroundTasks,
                         file: UploadFile = File(...)):
    snap = active_snapshot()
    if not snap:
        raise HTTPException(409, detail={"code": "v2_publish_required"})
    return await asyncio.to_thread(publish_engine.submit, _endpoint_runtime(request), snap.base,
                                   COMPILE_SCHEDULE_LOCK, "new_version", doc=doc_id, file=file,
                                   name=_safe_upload_name(file.filename), tasks=background_tasks)


# ─── POST /api/v1/upload (alias for ingest) ──────────────────────────────────

async def upload_document(
    request: Request, background_tasks: BackgroundTasks, file: UploadFile = File(...)
):
    """Frontend-compatible upload endpoint. 返回权威 doc_id + skipped 字段。"""
    if active_snapshot():
        return await asyncio.to_thread(publish_engine.submit, _endpoint_runtime(request),
            active_snapshot().base, COMPILE_SCHEDULE_LOCK, "upload", file=file,
            name=_safe_upload_name(file.filename), tasks=background_tasks)
    return _accept_upload(background_tasks, file, _endpoint_runtime(request))

# ─── POST /api/v1/ingest ─────────────────────────────────────────────────────

async def ingest_document(
    request: Request, background_tasks: BackgroundTasks, file: UploadFile = File(...)
):
    """Alias of /upload — 同一权威契约(权威 doc_id + skipped + 按 doc_id 编译)。"""
    if active_snapshot():
        return await asyncio.to_thread(publish_engine.submit, _endpoint_runtime(request),
            active_snapshot().base, COMPILE_SCHEDULE_LOCK, "upload", file=file,
            name=_safe_upload_name(file.filename), tasks=background_tasks)
    return _accept_upload(background_tasks, file, _endpoint_runtime(request))

# ─── POST /api/v1/search (sync JSON) ─────────────────────────────────────────

def _search_error_message(error: Exception, context: str) -> str:
    return f"⚠️ {QUOTA_MESSAGE}" if is_quota_error(error) else f"⚠️ {context}，请稍后重试"


def _audit_base(request: Request) -> Path:
    runtime = _endpoint_runtime(request)
    return _runtime_base_dir(runtime) if runtime else BASE_DIR


def _recovery_error(runtime):
    runtime.readiness.mark_recovery_required("publish_corrupt")
    raise HTTPException(503, detail={"code": "recovery_required"})


def _request_snapshot(runtime):
    if runtime is None:
        return None
    lock = runtime.txn_dir_lock
    base = _runtime_base_dir(runtime)
    try:
        if lock:
            require(lock.transaction_dir == realpath_norm(runtime.config.transaction_dir))
        if not lock or lock.library_mode != "v2_active":
            mode = evaluate_library_mode(base, runtime.config)
            require(not lock or lock.library_mode == mode, "library_mode_changed")
            if mode == "v1":
                return None
        snap = PublishedSnapshotReader(base, runtime.config).load()
        require(not lock or lock.library_id == snap.row["library_id"], "library_changed")
        return snap
    except Exception:
        _recovery_error(runtime)


async def get_job(request: Request, job_id: str):
    if not active_snapshot():
        raise HTTPException(404)
    runtime = _endpoint_runtime(request)
    try:
        return publish_engine.job_status(active_snapshot().base, runtime.config, job_id)
    except HTTPException:
        raise
    except Exception:
        _recovery_error(runtime)


def _live_conflicts(request: Request):
    with audit_context(base=_audit_base(request)):
        return extract_effective_contradictions(load_contradictions())


def _accepts_explicit_kwarg(fn, name):
    try:
        param = inspect.signature(fn).parameters.get(name)
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _filter_optional_kwargs(fn, native_fn, optional):
    if fn is native_fn:
        return optional
    return {key: value for key, value in optional.items() if _accepts_explicit_kwarg(fn, key)}


def _context_for_stream(query, docs, index, projected, history=None, *, verify_evidence=False):
    if not (active_snapshot() or verify_evidence or layer3_answer_stream is _search_module.layer3_answer_stream
            or _accepts_explicit_kwarg(layer3_answer_stream, "prepared_context")):
        return docs, projected, {}
    built = _search_module._build_layer3_context_detailed(
        query, docs, index, history, require_nonempty_text=True)
    used = built[2] if built else []
    ids = {d["id"] for d in used}
    conflicts = [r for r in projected or () if {r["doc_a"], r["doc_b"]} <= ids]
    return used, conflicts, {"prepared_context": built}


def _source_payload(docs):
    return [{"doc_id": d["id"], "title": d.get("title") or d["id"]} for d in docs]


def _stream_evidence(chunks, status, docs):
    emitted_text = "".join(chunks)
    pure_body = _search_module.strip_system_source_footer(emitted_text)
    evidence = (status["evidence_status"] if "evidence_status" in status
                else _search_module.classify_answer_evidence(pure_body, docs))
    return evidence, pure_body != emitted_text


def _snapshot_corruption(snap, error):
    return (snap is not None and isinstance(error, PublishError)
            and str(error) in ("snapshot_corrupt", "publish_corrupt"))


def _stream_conflicts(request, snap):
    if snap is None:
        return None
    try:
        return _live_conflicts(request)
    except PublishError as exc:
        if _snapshot_corruption(snap, exc):
            _recovery_error(_endpoint_runtime(request))
        raise


def _stream_failure(request, snap, error, message):
    if _snapshot_corruption(snap, error):
        runtime = _endpoint_runtime(request)
        if runtime is not None:
            runtime.readiness.mark_recovery_required("publish_corrupt")
    return _search_error_message(error, message)


async def search_endpoint(request: SearchQuery, http_request: Request):
    try:
        client = get_llm_client()
        base = _audit_base(http_request)
        with audit_context(base=base), bind_log_directory(base / "wiki"):
            used, status = [], {}
            options = _filter_optional_kwargs(search, _search_module.search, dict(
                used_docs_out=used, evidence_status_out=status, suppress_empty_sources=True))
            answer = search(request.query, client, verbose=False, **options)
            if active_snapshot() or "used_docs_out" in options or "evidence_status_out" in options:
                docs = status.get("used_docs", used)
                evidence = status.get("evidence_status")
                if evidence is None:
                    evidence = (_stream_evidence([answer], status, docs)[0] if docs else "no_candidates")
                sources = _source_payload(docs) if evidence in ("supported", "insufficient_evidence") else []
                return {"answer": answer, "sources": sources, "evidence_status": evidence}
        # 仅保留旧版非结构化检索实现的兼容分支。
        source_ids = list({m for m in re.findall(r'\[?(doc_\w+)\]?', answer)})
        index = _load_index()
        id_to_title = {d["id"]: d.get("title", d["id"]) for d in index.get("documents", [])}
        sources = [{"doc_id": sid, "title": id_to_title.get(sid)} for sid in source_ids]
        return {"answer": answer, "sources": sources}
    except Exception as e:
        if _snapshot_corruption(active_snapshot(), e):
            _recovery_error(_endpoint_runtime(http_request))
        return {"answer": _search_error_message(e, "搜索服务暂时不可用"),
                "sources": [], "evidence_status": "error"}

# ─── GET /api/v1/search/stream (SSE) ─────────────────────────────────────────

async def search_stream(q: str, http_request: Request):
    """SSE streaming search endpoint used by the Search page."""
    snap = active_snapshot()
    projected = _stream_conflicts(http_request, snap)

    async def generate():
        yield {"data": json.dumps({"type": "thought", "step": 1, "protocol": "search_stream_v2",
                                   "message": "🔍 初筛候选文档(BM25+本体扩展)..."})}
        failure_message = "检索失败"
        try:
            client = get_llm_client()
            index = _load_index()
            # Big-Loop #1: 本体查询扩展(缺失则降级纯 BM25)
            ontology = _load_ontology()

            # Layer 1
            candidates = layer1_filter(q, index, top_k=20, ontology=ontology)
            if not candidates:
                yield {"data": json.dumps({"delta": "⚠️ 未找到相关文档，请调整检索词。"})}
                yield {"data": "[DONE]"}
                return

            yield {"data": json.dumps({"type": "thought", "step": 2, "message": f"🧠 LLM 精选 Top-5(共{len(candidates)}篇候选)..."})}
            # Layer 2
            try:
                top_docs = layer2_score(q, candidates, client, os.environ.get("SEARCH_MODEL", "gpt-4o"), top_k=5)
            except PublishError:
                raise
            except Exception as exc:
                if is_quota_error(exc):
                    raise
                top_docs = []

            used_fallback = not top_docs
            if used_fallback:
                top_docs = _search_module.select_layer2_fallback(candidates, q, limit=3, ontology=ontology)
            top_docs, projected_hits, extra = _context_for_stream(
                q, top_docs, index, projected, verify_evidence=used_fallback)
            if not top_docs:
                yield {"data": json.dumps({"delta": "⚠️ 未找到相关文档，请调整检索词。"})}
                yield {"data": "[DONE]"}
                return

            # Layer 3 - 真流式(Big-Loop #5:layer3_answer_stream 逐 token)
            yield {"data": json.dumps({"type": "thought", "step": 3, "message": "✍️ 生成精确回答并注入原文引用..."})}
            failure_message = "生成回答时出错"
            contradictions = projected_hits if projected is not None else _live_conflicts(http_request)
            model = os.environ.get("SEARCH_MODEL", "gpt-4o")
            stream_status, emitted_chunks = {}, []
            extra.update(_filter_optional_kwargs(layer3_answer_stream, _search_module.layer3_answer_stream,
                dict(include_sources=False, suppress_empty_sources=True, status_out=stream_status)))
            for token in layer3_answer_stream(
                q, top_docs, client, model, index, contradictions=contradictions, **extra,
            ):
                emitted_chunks.append(token)
                yield {"data": json.dumps({"delta": token})}

            evidence, already_has_footer = _stream_evidence(emitted_chunks, stream_status, top_docs)
            sources = [] if evidence == "empty_response" else _source_payload(top_docs)
            yield {"data": json.dumps({"type": "source", "evidence_status": evidence, "sources": sources})}
            if not already_has_footer and evidence != "empty_response":
                label = (_search_module.CANDIDATE_SECTION_HEADER if evidence == "insufficient_evidence"
                         else "📎 **来源：**")
                entries = " | ".join(f"`{s['doc_id']}` {s['title']}" for s in sources)
                yield {"data": json.dumps({"section": "sources", "delta": f"\n\n{label} {entries}"})}
        except Exception as e:
            message = _stream_failure(http_request, snap, e, failure_message)
            yield {"data": json.dumps({"type": "error", "code": "stream_error"})}
            yield {"data": json.dumps({"delta": "\n\n" + message})}
        yield {"data": "[DONE]"}

    return EventSourceResponse(bound_stream(generate(), snap))

# ─── POST /api/v1/qa (SSE Q&A with thought trace) ────────────────────────────

async def qa_stream(request: QAQuery, http_request: Request):
    """SSE streaming Q&A used by the ChatPanel on /qa page.
    Emits: thought, source, entity, delta, done events.
    """
    snap = active_snapshot()
    projected = _stream_conflicts(http_request, snap)

    async def generate():
        failure_message = "服务异常"
        try:
            client = get_llm_client()
            index = _load_index()
            model = os.environ.get("SEARCH_MODEL", "gpt-4o")

            # Big-Loop #1: 本体查询扩展(缺失则降级纯 BM25)
            ontology = _load_ontology()
            history_kwargs = {"history": request.history} if request.history else {}
            expansion_terms = []
            if ontology:
                try:
                    queries = (request.query, _search_module.build_retrieval_query(
                        request.query, request.history))
                    expansion_terms = list(dict.fromkeys(
                        term for query in dict.fromkeys(queries)
                        for term in expand_query_with_ontology(query, ontology.get("ontology_tree", []))
                    ))
                except Exception:
                    expansion_terms = []

            # Step 1: Thought - BM25 filter
            yield {"data": json.dumps({"type": "thought", "step": 1, "message": "🔍 BM25 关键词初筛中..."})}
            if request.history and layer1_filter is _search_module.layer1_filter:
                candidates, hist_added_ids = _search_module._layer1_filter_with_history_ids(
                    request.query, index, top_k=20, ontology=ontology, history=request.history)
            else:
                candidates = layer1_filter(request.query, index, top_k=20, ontology=ontology,
                                           **history_kwargs)
                hist_added_ids = None

            # Step 1.5: 本体扩展的可 thought(若有扩展词,显式告知用户)
            if expansion_terms:
                shown = ", ".join(expansion_terms[:8])
                yield {"data": json.dumps({"type": "thought", "step": 1, "message": f"🧭 本体扩展词: {shown}"})}

            if not candidates:
                yield {"data": json.dumps({"type": "delta", "text": "⚠️ 未找到相关文档，请调整提问关键词。"})}
                yield {"data": json.dumps({"type": "done"})}
                return

            # Step 2: Thought - LLM scoring
            yield {"data": json.dumps({"type": "thought", "step": 2, "message": f"🧠 LLM 精选候选文档 ({len(candidates)} → Top-5)..."})}
            try:
                top_docs = layer2_score(request.query, candidates, client, model, top_k=5, **history_kwargs)
            except PublishError:
                raise
            except Exception as exc:
                if is_quota_error(exc):
                    raise
                top_docs = []

            used_fallback = not top_docs
            if used_fallback:
                top_docs = _search_module.select_layer2_fallback(
                    candidates, request.query, request.history, limit=3, ontology=ontology,
                    history_doc_ids=hist_added_ids)
            top_docs, projected_hits, extra = _context_for_stream(
                request.query, top_docs, index, projected, request.history,
                verify_evidence=used_fallback)
            if not top_docs:
                yield {"data": json.dumps({"type": "delta", "text": "⚠️ 未找到相关文档，请调整提问关键词。"})}
                yield {"data": json.dumps({"type": "done"})}
                return
            # Step 3: Emit sources
            source_ids = [d["id"] for d in top_docs]
            id_to_title = {d["id"]: d.get("title") or d["id"] for d in top_docs}
            citations = [
                {"ref": f"[{i+1}]", "doc_id": sid, "title": id_to_title.get(sid)}
                for i, sid in enumerate(source_ids)
            ]
            yield {"data": json.dumps({"type": "source", "citations": citations})}

            # Step 4: Emit entity highlights
            yield {"data": json.dumps({"type": "entity", "ids": source_ids})}

            # Step 5: Thought - generating answer
            yield {"data": json.dumps({"type": "thought", "step": 3, "message": "✍️ 生成精确回答并注入原文引用..."})}

            # Step 6: Stream answer (Big-Loop #5: 真流式透传 token,首 token 立即可见)
            failure_message = "生成回答失败"
            contradictions = projected_hits if projected is not None else _live_conflicts(http_request)
            stream_status, emitted_chunks = {}, []
            extra.update(_filter_optional_kwargs(layer3_answer_stream, _search_module.layer3_answer_stream,
                dict(suppress_empty_sources=True, status_out=stream_status)))
            for token in layer3_answer_stream(
                request.query, top_docs, client, model, index,
                contradictions=contradictions, history=request.history, **extra,
            ):
                if token:
                    emitted_chunks.append(token)
                    yield {"data": json.dumps({"type": "delta", "text": token})}
            evidence, _ = _stream_evidence(emitted_chunks, stream_status, top_docs)
            if evidence in ("insufficient_evidence", "empty_response"):
                yield {"data": json.dumps({"type": "source", "citations": []})}
                yield {"data": json.dumps({"type": "entity", "ids": []})}

        except Exception as e:
            message = _stream_failure(http_request, snap, e, failure_message)
            yield {"data": json.dumps({"type": "delta", "text": "\n\n" + message})}
        yield {"data": json.dumps({"type": "done"})}

    return EventSourceResponse(bound_stream(generate(), snap))

# ─── POST /api/v1/lint ────────────────────────────────────────────────────────

async def lint_endpoint():
    linter = Linter(active_snapshot().base if active_snapshot() else BASE_DIR)
    # 保留 GBK 控制台保护，客户端延迟到确认至少两篇文档后初始化。
    with redirect_stdout(io.StringIO()):
        report = linter.run_lint(missing=linter.detect_missing_concepts(),
                                 missing_concepts_status="not_evaluated",
                                 client_factory=get_llm_client)
    return {"status": "success", "report": report}


# ─── GET/POST /api/v1/consistency (Big-Loop #3: 跨文档一致性稽核) ─────────────

async def consistency_get(request: Request):
    with audit_context(base=_audit_base(request)):
        report = await asyncio.to_thread(load_contradictions)
        snap = active_snapshot()
        if snap:
            from scripts.consistency import project_active_report
            report = dict(project_active_report(report, snap.base), generation_id=snap.row["generation_id"])
        else:
            effective = await asyncio.to_thread(extract_effective_contradictions, report)
            report = dict(report, effective_contradictions=effective)
    checked = report.get("candidates_checked")
    return {**report, "status": "success",
            "candidates_checked": checked if type(checked) is int and checked >= 0 else 0}


_AUDIT_ERRORS = {
    "model_quota": "模型服务额度不足，请恢复额度后重试",
    "llm_configuration": "模型服务不可用，请检查配置后重试",
    "audit_failed": "稽核失败，请稍后重试",
}


def _audit_error(report):
    code = report.get("error_code")
    if code not in _AUDIT_ERRORS:
        code = "audit_failed"
    return dict(report, status="error", message=_AUDIT_ERRORS[code], error_code=code,
                candidates_checked=0, total=0, contradictions=[], effective_contradictions=[],
                publish_confirmed=False, persisted=False)


class ConsistencyRequest(BaseModel):
    retry_failed_only: bool = False
    base_run_id: str | None = None


@contextmanager
def _consistency_guard(runtime):
    """E005 lock order. Never hold a compile lock during model inference."""
    if runtime is None:
        raise HTTPException(503, detail={"code": "recovery_required"})
    if not COMPILE_SCHEDULE_LOCK.acquire(blocking=False):
        raise HTTPException(409, detail={"code": "compile_in_progress"})
    try:
        if not COMPILE_EXECUTION_LOCK.acquire(blocking=False):
            raise HTTPException(409, detail={"code": "compile_in_progress"})
        try:
            try:
                runtime.readiness.require_ready()
            except RuntimeError:
                raise HTTPException(503, detail={"code": "recovery_required"}) from None
            snap = _request_snapshot(runtime)
            if snap and snap.busy or not snap and _list_active_manifests_guarded(runtime):
                raise HTTPException(409, detail={"code": "compile_in_progress"})
            with bind_snapshot(snap):
                yield
        finally:
            COMPILE_EXECUTION_LOCK.release()
    finally:
        COMPILE_SCHEDULE_LOCK.release()


def _consistency_worker(runtime, body, cancelled):
    client_error = "llm_configuration"
    try:
        client = get_llm_client()
    except Exception as exc:
        client = None
        if is_quota_error(exc):
            client_error = "model_quota"
    model = os.getenv("RELATE_MODEL") or os.getenv("SEARCH_MODEL") or "gpt-4o"
    with audit_context(base=_runtime_base_dir(runtime), cancel_event=cancelled,
                       publish_guard=lambda: _consistency_guard(runtime), client_error=client_error):
        if body and body.retry_failed_only:
            return run_consistency_check(client, model, retry_failed_only=True, base_run_id=body.base_run_id)
        return run_consistency_check(client, model)


async def consistency_run(request: Request, body: ConsistencyRequest | None = Body(default=None)):
    cancelled = threading.Event()
    try:
        report = await asyncio.to_thread(_consistency_worker, _endpoint_runtime(request), body, cancelled)
        if report.get("status") == "error":
            return _audit_error(report)
        return {"status": "success", **report}
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except ConsistencyConflict as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from None
    except HTTPException:
        raise
    except Exception:
        return _audit_error({})


# ─── E005 Task 8:lifespan、单实例锁与启动恢复门禁 ────────────────────────────

def _build_lifespan(base_dir: Path):
    """Hold both locks across read-only admission, recovery, serving and shutdown."""
    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        config = load_compile_runtime_config(base_dir)
        t = config.transaction_dir
        validate_v2_transaction_dir(base_dir, t)
        with library_locks(base_dir, t) as (instance, locks), held_library_lock_scope(base_dir, t):
            txn, = locks
            try:
                mode = recover_library(base_dir, config)
                if mode == "v2_active":
                    require(t.is_dir() and (t / EXTERNAL).is_file(), "missing_transaction_root")
                    probe_durable_directory(t)
                if mode == "v1":
                    require(evaluate_library_mode(base_dir, config) == "v1")
                    probe_durable_directory(t)
                    report = recover_startup(base_dir, config)
                    for warning in report.warnings:
                        logger.warning("startup recovery warning: %s", warning)
                    if not report.ready:
                        for blocker in report.blockers:
                            logger.error("startup recovery blocker: %s", blocker)
                        raise RuntimeError(f"startup recovery blocked ({len(report.blockers)} blockers)")
                txn.library_mode = mode
                txn.library_id = local_binding(base_dir)["library_id"] if mode == "v2_active" else None
                app.state.runtime = AppRuntime(config, ServiceReadiness(), instance, base_dir, txn)
                yield
            finally:
                app.state.runtime = None

    return _lifespan


def create_app(
    base_dir: Path | str | None = None,
    *,
    allow_unmanaged: bool = False,
    allow_path_override: bool = False,
) -> FastAPI:
    """应用工厂。

    - base_dir:知识库根目录(事务目录、实例锁、启动恢复的作用域);
      默认模块级 BASE_DIR(生产 uvicorn 路径)。
    - allow_unmanaged: 仅测试使用的显式 opt-in。纯 TestClient(非上下文
      管理器)不执行 lifespan,app.state.runtime 不存在;设 True 时该情形
      按 ready 放行,设 False(默认,生产语义)时 fail-closed 返回 503。
      生产 ASGI 服务器必经 lifespan,此旗标不得用于生产实例。
    - allow_path_override: 仅测试使用的显式 opt-in。路由处理器依赖模块级
      路径常量(BASE_DIR/RAW_DIR/ORIGINALS_DIR/INDEX_FILE 等,单实例
      合同),lifespan 的 base_dir 只作用于 config/实例锁/启动恢复;
      base_dir 与模块 BASE_DIR 不一致而未 opt-in 时直接拒绝(fail-closed),
      避免 app 对仓库 X 报 ready 却在默认仓库上读写。仅当测试已同步
      monkeypatch 重绑定模块路径常量时才允许设 True。
    """
    resolved_base = Path(base_dir) if base_dir is not None else BASE_DIR
    if (
        resolved_base.resolve() != BASE_DIR.resolve()
        and not allow_path_override
    ):
        raise ValueError(
            "create_app base_dir 与模块 BASE_DIR 不一致:路由处理器依赖模块级 "
            "路径常量(单实例合同),仅测试可在显式 allow_path_override=True "
            "并同步重绑定模块常量后覆盖"
        )

    app = FastAPI(
        title="Karpathy-Style LLM Wiki API",
        version="2.0.0",
        lifespan=_build_lifespan(resolved_base),
    )
    app.state.base_dir = resolved_base
    app.state.allow_unmanaged = allow_unmanaged

    @app.middleware("http")
    async def recovery_gate(request: Request, call_next):
        """全局业务门禁(设计 §19):readiness != ready 时,除 health/ready 外
        一律 503 {"detail": {"code": "recovery_required"}}(单向、fail-closed)。"""
        path = request.url.path.rstrip("/")
        replacement = request.method == "POST" and re.fullmatch(r"/api/v1/docs/[^/]+/versions", path)
        if request.url.path in GATE_EXEMPT_PATHS:
            return await call_next(request)
        runtime = getattr(request.app.state, "runtime", None)
        if runtime is None:
            if getattr(request.app.state, "allow_unmanaged", False):
                if replacement:
                    return JSONResponse(status_code=409, content={"detail": {"code": "v2_publish_required"}})
                return await call_next(request)
            logger.error(
                "rejecting %s %s: runtime absent (lifespan not run)",
                request.method, request.url.path,
            )
            return JSONResponse(status_code=503, content=RECOVERY_REQUIRED_BODY)
        mode, reason = runtime.readiness.snapshot()
        if mode != "ready":
            # reason 仅服务端日志,绝不进入公共响应体。
            logger.warning(
                "gate rejecting %s %s: service_mode=%s reason=%s",
                request.method, request.url.path, mode, reason,
            )
            return JSONResponse(status_code=503, content=RECOVERY_REQUIRED_BODY)
        legacy_write = (
            request.method == "POST" and (path in ("/api/v1/upload", "/api/v1/ingest")
                                           or re.fullmatch(r"/api/v1/docs/[^/]+/recompile", path))
            or request.method == "DELETE" and re.fullmatch(r"/api/v1/docs/[^/]+", path)
        )
        try:
            snap = _request_snapshot(runtime)
        except HTTPException:
            return JSONResponse(status_code=503, content=RECOVERY_REQUIRED_BODY)
        if replacement and not snap:
            return JSONResponse(status_code=409, content={"detail": {"code": "v2_publish_required"}})
        if (legacy_write or replacement) and snap and snap.busy:
            return JSONResponse(status_code=409, content={"detail": {"code": "knowledge_base_busy"}})
        with bind_snapshot(snap):
            if runtime.txn_dir_lock and not snap:
                with held_library_lock_scope(_runtime_base_dir(runtime), runtime.config.transaction_dir):
                    return await call_next(request)
            return await call_next(request)

    # CORS 在门禁之后注册,成为最外层中间件,门禁 503 响应同样携带 CORS 头。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            # 常规本地 dev(3000)+ UAT 隔离 live 套件(3001);均为本地回环,非生产策略。
            "http://localhost:3000", "http://127.0.0.1:3000",
            "http://localhost:3001", "http://127.0.0.1:3001",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 路由注册(处理器为模块级函数,路径常量仍在调用时解析模块属性,
    # 既有测试的 monkeypatch 语义保持不变)。
    app.get("/api/v1/health")(health)
    app.get("/api/v1/ready")(ready)
    app.get("/api/v1/wiki/index")(wiki_index)
    app.get("/api/v1/graph")(graph_data)
    app.get("/api/v1/ontology")(ontology_data)
    app.get("/api/v1/entity-graph")(entity_graph)
    app.get("/api/v1/docs")(list_docs)
    app.get("/api/v1/jobs/{job_id}")(get_job)
    app.get("/api/v1/docs/{doc_id}")(get_doc)
    app.get("/api/v1/docs/{doc_id}/versions")(get_versions)
    app.post("/api/v1/docs/{doc_id}/versions")(upload_version)
    app.delete("/api/v1/docs/{doc_id}")(delete_doc)
    app.post("/api/v1/docs/{doc_id}/recompile")(recompile_doc_endpoint)
    app.post("/api/v1/upload")(upload_document)
    app.post("/api/v1/ingest")(ingest_document)
    app.post("/api/v1/search")(search_endpoint)
    app.get("/api/v1/search/stream")(search_stream)
    app.post("/api/v1/qa")(qa_stream)
    app.post("/api/v1/lint")(lint_endpoint)
    app.get("/api/v1/consistency")(consistency_get)
    app.post("/api/v1/consistency")(consistency_run)

    from api.workspace_orchestrator import WorkspaceDependencies, register_workspace

    def workspace_dependencies():
        return WorkspaceDependencies(
            BASE_DIR, _runtime_base_dir, _endpoint_runtime, _current_service_mode, _stream_failure,
            _load_index, _load_document_catalog, graph_data, _load_ontology, get_llm_client,
            layer1_filter, layer2_score, layer3_answer_stream,
        )

    register_workspace(app, workspace_dependencies)
    return app


# 生产入口(uvicorn api.main:app):严格 fail-closed 语义;
# lifespan 在服务器启动时执行,import 时不触发、不创建 .runtime。
app = create_app()
