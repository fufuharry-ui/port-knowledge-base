import os
import requests
from pathlib import Path


def _embedding_config():
    config = {}
    try:
        lines = (Path(__file__).parent.parent / ".env").read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().startswith("EMBEDDING_"):
            config.setdefault(key.strip(), value.strip())
    config.update({k: v for k, v in os.environ.items() if k.startswith("EMBEDDING_")})
    return config


class EmbeddingClient:
    def __init__(self):
        config = _embedding_config()
        self.api_key = config.get("EMBEDDING_API_KEY", "")
        self.base_url = config.get("EMBEDDING_BASE_URL", "https://api.openai.com/v1")
        self.model = config.get("EMBEDDING_MODEL_NAME", "text-embedding-3-small")

        if not self.api_key:
            raise RuntimeError(
                "[EmbeddingClient] EMBEDDING_API_KEY 未设置。\n"
                "请在 .env 或环境变量中配置：\n"
                "  EMBEDDING_API_KEY=<your-key>\n"
                "  EMBEDDING_BASE_URL=<api-base-url>\n"
                "  EMBEDDING_MODEL_NAME=<model-name>"
            )

        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        })

    def get_embedding(self, text: str) -> list[float]:
        if not text.strip():
            return [0.0] * 1536

        try:
            res = self.session.post(
                f"{self.base_url.rstrip('/')}/embeddings",
                json={"input": text, "model": self.model},
                timeout=10
            )
            res.raise_for_status()
            data = res.json()
            return data["data"][0]["embedding"]
        except Exception as e:
            print(f"[ERROR] Embedding fetch failed: {e}")
            return [0.0] * 1536
