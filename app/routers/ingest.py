"""Read-only legacy document routes. Reject uploads before multipart parsing."""
import yaml
from fastapi import APIRouter, Depends, HTTPException

from app.config import (Settings, get_settings, checked_response, reject_legacy_write,
                        verify_app_library_state, recheck_app_snapshot)
from app.schemas import DocListResponse, DocMeta

router = APIRouter()


@router.post("/upload")
def upload_document(settings: Settings = Depends(get_settings)):
    reject_legacy_write(settings)


@router.get("/docs")
async def list_docs(settings: Settings = Depends(get_settings)):
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        docs = snap.catalog()
        return checked_response(settings, snap, dict(documents=docs, total=len(docs)))
    docs = []
    if settings.index_file.exists():
        with settings.index_file.open(encoding="utf-8") as f:
            index = yaml.safe_load(f) or {}
        docs = [_legacy_meta(item, "") for item in index.get("documents", [])]
    return checked_response(settings, snap, DocListResponse(documents=docs, total=len(docs)))


def _legacy_meta(meta, default):
    return DocMeta(id=meta.get("id", default), **{k: meta.get(k) for k in (
        "title", "status", "char_count", "language", "ingested_at", "source_type")})


@router.get("/docs/{doc_id}")
async def get_doc(doc_id: str, settings: Settings = Depends(get_settings)):
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        for doc in snap.catalog():
            if doc["id"] == doc_id:
                return checked_response(settings, snap, dict(doc, generation_id=snap.row["generation_id"]))
    else:
        meta_path = settings.raw_dir / f"{doc_id}.meta.yaml"
        if meta_path.exists():
            with meta_path.open(encoding="utf-8") as f:
                return checked_response(settings, snap, _legacy_meta(yaml.safe_load(f) or {}, doc_id))
    recheck_app_snapshot(settings.base_dir, snap)
    raise HTTPException(status_code=404, detail=f"文档 {doc_id} 不存在")
