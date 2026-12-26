"""E005 运行时门禁原语:编译运行时配置、单 API 实例锁、服务就绪门禁。

对应设计文档第 6 节(部署模型与配置)与第 19 节(服务门禁)。
本模块不读取真实知识库目录;所有路径由调用方以 base_dir 显式注入。
"""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import portalocker

from api.durable_fs import durable_makedirs

ENV_TRANSACTION_DIR = "COMPILE_TRANSACTION_DIR"
ENV_TIMEOUT_SECONDS = "COMPILE_TIMEOUT_SECONDS"
ENV_TERMINATION_GRACE_SECONDS = "COMPILE_TERMINATION_GRACE_SECONDS"

DEFAULT_TIMEOUT_SECONDS = 1800
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 86400

DEFAULT_TERMINATION_GRACE_SECONDS = 5
MIN_TERMINATION_GRACE_SECONDS = 1
MAX_TERMINATION_GRACE_SECONDS = 60


@dataclass(frozen=True)
class CompileRuntimeConfig:
    transaction_dir: Path
    upload_intake_dir: Path
    instance_lock_path: Path
    timeout_seconds: int
    termination_grace_seconds: int


def _parse_bounded_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if not minimum <= value <= maximum:
        raise ValueError(
            f"{name} must be between {minimum} and {maximum}, got {value}"
        )
    return value


COMPILE_KEYS = {ENV_TRANSACTION_DIR, ENV_TIMEOUT_SECONDS, ENV_TERMINATION_GRACE_SECONDS}


def realpath_norm(path: Path | str) -> Path:
    return Path(os.path.normcase(os.path.realpath(str(path))))


def redirected(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def txn_lock_path(txn_dir: Path) -> Path:
    norm = realpath_norm(txn_dir)
    digest = hashlib.sha256(str(norm).encode("utf-8")).hexdigest()[:32]
    return norm.parent / ".port-kb-txn-locks" / f"txn-{digest}.lock"


def validate_transaction_dir(base_dir: Path, txn_dir: Path) -> Path:
    """Check lexical reservations and their physical destinations, without creating either."""
    base = realpath_norm(base_dir)
    runtime = base_dir / ".runtime"
    t = realpath_norm(txn_dir)
    lock = txn_lock_path(t)
    reserved = [base_dir / name for name in ("originals", "raw", "wiki", "meta")]
    reserved += [runtime / name for name in (
        "upload-intake", "job-receipts", "consistency-snapshots",
        "api-instance.lock", "publish-bootstrap-intent.yaml",
    )]
    if runtime.is_dir():
        reserved.extend(p for p in runtime.iterdir()
                        if p.name.casefold().startswith("bootstrap-seed-"))
    bad = ValueError("unsafe COMPILE_TRANSACTION_DIR")
    if (t == t.parent or base.is_relative_to(t) or t == realpath_norm(runtime)
            or redirected(lock.parent) or redirected(lock) or overlaps(t, lock.parent)
            or redirected(runtime / "api-instance.lock")):
        raise bad
    for candidate in (Path(os.path.abspath(txn_dir)), t, lock):
        parts = [part.casefold() for part in candidate.parts]
        if (".port-kb-txn-locks" in (parts[:-2] if candidate == lock else parts)
                or any(a == ".runtime" and b.startswith("bootstrap-seed-")
                       for a, b in zip(parts, parts[1:]))):
            raise bad
        for path in reserved:
            if overlaps(candidate, realpath_norm(path)) or overlaps(candidate, path.absolute()):
                raise bad
    if any(overlaps(lock.parent, realpath_norm(path)) for path in reserved):
        raise bad
    return t


def _file_config(base: Path) -> dict[str, str]:
    values = {}
    try:
        lines = (base / ".env").read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() in COMPILE_KEYS:
            values.setdefault(key.strip(), value.strip().strip("\"'"))
    return values


def load_compile_runtime_config(
    base_dir: Path, env: Mapping[str, str] | None = None
) -> CompileRuntimeConfig:
    """解析编译运行时配置。

    - COMPILE_TRANSACTION_DIR: 相对路径以 base_dir 解析,绝对路径原样使用;
    - COMPILE_TIMEOUT_SECONDS: 60–86400,默认 1800;
    - COMPILE_TERMINATION_GRACE_SECONDS: 1–60,默认 5;
    - 非法值抛出命名对应环境变量的 ValueError。
    """
    base_dir = Path(base_dir)
    source = os.environ if env is None else env
    env = {**_file_config(base_dir), **source}

    runtime_root = base_dir / ".runtime"

    raw_transaction_dir = env.get(ENV_TRANSACTION_DIR)
    if raw_transaction_dir and str(raw_transaction_dir).strip():
        candidate = Path(str(raw_transaction_dir).strip())
        transaction_dir = (
            candidate if candidate.is_absolute() else base_dir / candidate
        )
    else:
        transaction_dir = runtime_root / "compile-transactions"

    validate_transaction_dir(base_dir, transaction_dir)
    return CompileRuntimeConfig(
        transaction_dir=transaction_dir,
        upload_intake_dir=runtime_root / "upload-intake",
        instance_lock_path=runtime_root / "api-instance.lock",
        timeout_seconds=_parse_bounded_int(
            env,
            ENV_TIMEOUT_SECONDS,
            DEFAULT_TIMEOUT_SECONDS,
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
        ),
        termination_grace_seconds=_parse_bounded_int(
            env,
            ENV_TERMINATION_GRACE_SECONDS,
            DEFAULT_TERMINATION_GRACE_SECONDS,
            MIN_TERMINATION_GRACE_SECONDS,
            MAX_TERMINATION_GRACE_SECONDS,
        ),
    )


class ApiInstanceLock:
    """跨平台单 API 实例排他锁。

    acquire() 通过 portalocker.Lock(path, mode="a", timeout=0) 非阻塞获取;
    第二个句柄获取同一路径时立即失败,以此保证单 API 实例合同。
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._handle: portalocker.Lock | None = None

    def acquire(self) -> None:
        if self._handle is not None:
            raise RuntimeError("ApiInstanceLock already acquired")
        # R6-P1-1: 锁父目录(.runtime)必须经耐久原语创建——裸 mkdir 会让
        # 后续 probe 的 durable_makedirs 误判"已存在",跳过 .runtime 条目
        # 的父目录 fsync(掉电可能丢失 .runtime 目录条目)。
        durable_makedirs(self._path.parent)
        handle = portalocker.Lock(str(self._path), mode="a", timeout=0)
        handle.acquire()
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            handle.release()

    def __enter__(self) -> "ApiInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


class TxnDirLock(ApiInstanceLock):
    """Never unlink a lock file. Other waiters must see the same inode."""

    def __init__(self, txn_dir: Path):
        self.library_mode: str | None = None
        self.library_id: str | None = None
        self.transaction_dir = realpath_norm(txn_dir)
        super().__init__(txn_lock_path(self.transaction_dir))

    def acquire(self):
        if redirected(self._path.parent) or redirected(self._path):
            raise RuntimeError("unsafe_transaction_lock")
        super().acquire()


@contextmanager
def library_locks(base: Path, *directories: Path):
    paths = [validate_transaction_dir(base, d) for d in directories]
    if any(overlaps(a, b) for i, a in enumerate(paths) for b in paths[i+1:]):
        raise ValueError("overlapping_transaction_directories")
    owner = realpath_norm(base)
    with ExitStack() as stack:
        api_lock = stack.enter_context(ApiInstanceLock(base / ".runtime/api-instance.lock"))
        locks = [stack.enter_context(TxnDirLock(p)) for p in sorted(paths, key=str)]
        if owner != realpath_norm(base) or paths != [
            validate_transaction_dir(base, d) for d in directories
        ]:
            raise RuntimeError("directory_changed")
        yield api_lock, locks


class ServiceReadiness:
    def __init__(self) -> None:
        self._mode = "ready"
        self._reason_code: str | None = None
        self._lock = threading.Lock()

    def mark_recovery_required(self, reason_code: str) -> None:
        with self._lock:
            self._mode = "recovery_required"
            self._reason_code = reason_code

    def require_ready(self) -> None:
        with self._lock:
            if self._mode != "ready":
                raise RuntimeError("recovery_required")

    def snapshot(self) -> tuple[str, str | None]:
        with self._lock:
            return self._mode, self._reason_code
