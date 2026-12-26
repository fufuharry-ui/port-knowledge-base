"""The legacy entry point has no write authority."""
from pathlib import Path

from api.publish_binding import PublishError


def compile_then_relate(doc_id: str, base_dir: Path, settings=None) -> None:
    raise PublishError("legacy_app_write_disabled")
