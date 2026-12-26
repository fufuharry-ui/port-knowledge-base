"""
app/config.py — 统一配置管理
从环境变量 / .env 文件读取配置，供所有路由共享。
"""

import os
from pathlib import Path
from functools import lru_cache

from fastapi import HTTPException

from api.publish_binding import LOCAL, classify_v2_evidence, entries, present, require
from api.publish_reader import PublishedSnapshotReader
from api.runtime_guard import load_compile_runtime_config, redirected


def _load_dot_env(env_file: Path):
    """手动解析 .env 文件，兼容无 python-dotenv 环境"""
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


class Settings:
    """全局配置，支持通过环境变量 KB_BASE_DIR 重定向（供测试使用）"""

    def __init__(self):
        # 支持测试注入 KB_BASE_DIR
        env_base = os.environ.get("KB_BASE_DIR")
        if env_base:
            self.base_dir = Path(env_base)
        else:
            # 默认：本文件的父目录的父目录（即项目根）
            self.base_dir = Path(__file__).parent.parent

        # 加载 .env（如果还没通过环境变量注入）
        _load_dot_env(self.base_dir / ".env")

        self.raw_dir = self.base_dir / "raw"
        self.wiki_dir = self.base_dir / "wiki"
        self.meta_dir = self.base_dir / "meta"
        self.originals_dir = self.base_dir / "originals"
        self.ontology_dir = self.meta_dir / "ontology"
        self.relations_dir = self.meta_dir / "relations"

        self.index_file = self.wiki_dir / "index.yaml"
        self.kg_file = self.relations_dir / "knowledge_graph.yaml"
        self.global_ontology_file = self.ontology_dir / "global_ontology.yaml"

        self.openai_api_key: str = os.environ.get("OPENAI_API_KEY", "")
        self.openai_base_url: str = os.environ.get("OPENAI_BASE_URL", "")
        self.compile_model: str = os.environ.get("COMPILE_MODEL", "qwen-plus")
        self.search_model: str = os.environ.get("SEARCH_MODEL", "qwen-plus")
        self.relate_model: str = os.environ.get("RELATE_MODEL", "qwen-plus")


def verify_app_library_state(base_dir):
    """Read-only admission. The legacy server never owns a recovery lease."""
    try:
        base = Path(base_dir)
        cfg = load_compile_runtime_config(base)
        ev = classify_v2_evidence(base, cfg)
        if ev.mode == "v1":
            require(not present(base / LOCAL))
            return None
        require(ev.mode == "v2_active" and not (ev.folders or ev.staging or ev.cleanup or ev.probes))
        require(not redirected(cfg.upload_intake_dir) and not entries(cfg.upload_intake_dir))
        snap = PublishedSnapshotReader(base, cfg).load()
        require(not snap.busy)
        return snap
    except Exception:
        raise HTTPException(503, detail={"code": "recovery_required"}) from None


def recheck_app_snapshot(base_dir, snap):
    current = verify_app_library_state(base_dir)
    if (snap is None) != (current is None) or (snap and current.cache_scope != snap.cache_scope):
        raise HTTPException(503, detail={"code": "recovery_required"})


def checked_response(settings, snap, result):
    recheck_app_snapshot(settings.base_dir, snap)
    return result if snap else result.model_dump()


def reject_legacy_write(settings):
    verify_app_library_state(settings.base_dir)
    raise HTTPException(409, detail={"code": "legacy_app_write_disabled"})


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """单例 Settings，供 FastAPI Depends() 使用。
    注意：测试中若需要新实例，使用 get_settings.cache_clear()
    """
    return Settings()
