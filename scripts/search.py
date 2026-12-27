"""
scripts/search.py — 渐进式三层检索脚本
实现 ANTIGRAVITY.md 第 3.3 节定义的 Context Stuffing 检索流程：
  Layer 1: 本体关键词 BM25 粗筛  → Top-20
  Layer 2: LLM 摘要相关性评分  → Top-5
  Layer 3: LLM 精确回答 + 引用  → 最终输出

用法:
  python scripts/search.py "港口岸桥远控的网络延迟要求是多少？"
  python scripts/search.py  （进入交互模式）
"""

import hashlib
import inspect
import itertools
import json
import logging
import math
from collections import Counter, OrderedDict
from contextlib import nullcontext
import os
import re
import sys
import time
import threading
import weakref
from urllib.parse import urlsplit
from datetime import timezone, timedelta
from pathlib import Path

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.publish_reader import active_snapshot, check_output, snapshot_for, bind_snapshot
from api.publish_binding import PublishError
from scripts.embedding_client import EmbeddingClient as _CANONICAL_EMBEDDING_CLIENT


class CacheScopeConflict(PublishError):
    pass


class WorkspaceCancelled(RuntimeError):
    pass


def _check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise WorkspaceCancelled()


def _sleep_cancellable(seconds, cancel_event):
    if cancel_event is None:
        time.sleep(seconds)
    elif cancel_event.wait(seconds):
        raise WorkspaceCancelled()


def _optional_args(fn, **values):
    """Old adapters may implement only the original signature."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return values
    return {k: v for k, v in values.items() if k in params
            and params[k].kind != inspect.Parameter.POSITIONAL_ONLY}


# Allocations inside cache operations can trigger cyclic GC. A weakref cleanup
# then runs on the same thread and must be able to re-enter this lock.
_CACHE_LOCK = threading.RLock()

if __package__:
    from .model_errors import is_quota_error
else:
    from model_errors import is_quota_error

BASE_DIR = Path(__file__).parent.parent
RAW_DIR = BASE_DIR / "raw"
WIKI_DIR = BASE_DIR / "wiki"
INDEX_FILE = WIKI_DIR / "index.yaml"
# Big-Loop #1: 全局本体树路径(查询扩展读取)。模块常量,便于测试隔离
# (见 tests/conftest.py patch_search_paths)。
GLOBAL_ONTOLOGY_FILE = BASE_DIR / "meta" / "ontology" / "global_ontology.yaml"
TZ_CST = timezone(timedelta(hours=8))

logger = logging.getLogger(__name__)


# ─── LLM 客户端 ──────────────────────────────────────────────────────────────

def get_llm_client():
    from openai import OpenAI
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k.strip().upper() in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "SEARCH_MODEL",
                                        "SCORE_ENABLE_THINKING", "ANSWER_ENABLE_THINKING"}:
                    os.environ.setdefault(k.strip(), v.strip())
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("未找到 OPENAI_API_KEY，请在 .env 中配置。")
    base_url = os.environ.get("OPENAI_BASE_URL")
    return OpenAI(api_key=api_key, max_retries=0, **({"base_url": base_url} if base_url else {}))


def llm_call_text(client, model, system, user, retries=3):
    """返回文本（非 JSON）的 LLM 调用"""
    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system},
                           {"role": "user", "content": user}],
                temperature=0.3,
            )
            return resp.choices[0].message.content.strip()
        except Exception as e:
            if is_quota_error(e) or attempt == retries - 1:
                raise
            time.sleep(5 * (attempt + 1))


def llm_call_text_stream(client, model, system, user, retries=3, enable_thinking=True, *,
                         cancel_event=None, retry_after_first_token=True):
    """流式返回文本 token 的 generator(Big-Loop #5)。

    真流式:逐 token yield,首 token 不等全生成。
    enable_thinking: qwen3 思考模型默认开思考(首 token 慢 ~30s);Layer3 传 False
    可关思考(首 token ~0.4s,实测提速 11x,核心答案质量保留——Context Stuffing
    已喂全文,思考非必需)。非 qwen3 模型该参数被忽略(extra_body 透传)。
    """
    _check_cancelled(cancel_event)
    emitted_any = False
    last_err = None
    extra_body = {"enable_thinking": enable_thinking}
    for attempt in range(retries):
        _check_cancelled(cancel_event)
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system},
                           {"role": "user", "content": user}],
                temperature=0.3,
                stream=True,
                extra_body=extra_body,
            )
            _check_cancelled(cancel_event)
            for chunk in resp:
                _check_cancelled(cancel_event)
                if not getattr(chunk, "choices", None):
                    continue
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None)
                if content:
                    _check_cancelled(cancel_event)
                    yield content
                    emitted_any = True
                    _check_cancelled(cancel_event)
            _check_cancelled(cancel_event)
            return  # 流式成功完成
        except Exception as e:
            if isinstance(e, PublishError):
                raise
            _check_cancelled(cancel_event)
            if isinstance(e, WorkspaceCancelled):
                raise
            if is_quota_error(e) or (emitted_any and not retry_after_first_token):
                raise
            last_err = e
            if attempt < retries - 1:
                _sleep_cancellable(5 * (attempt + 1), cancel_event)
    raise last_err if last_err else RuntimeError("stream failed")


def llm_call_json(client, model, system, user, retries=3, enable_thinking=True, *, cancel_event=None):
    _check_cancelled(cancel_event)
    for attempt in range(retries):
        _check_cancelled(cancel_event)
        try:
            resp = client.chat.completions.create(
                model=model,
                response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system},
                           {"role": "user", "content": user}],
                temperature=0.1,
                extra_body={"enable_thinking": enable_thinking},
            )
            _check_cancelled(cancel_event)
            return json.loads(resp.choices[0].message.content)
        except Exception as e:
            if isinstance(e, PublishError):
                raise
            _check_cancelled(cancel_event)
            if isinstance(e, WorkspaceCancelled):
                raise
            if is_quota_error(e) or attempt == retries - 1:
                raise
            _sleep_cancellable(5 * (attempt + 1), cancel_event)


# ─── Layer 1：BM25 关键词粗筛 ────────────────────────────────────────────────

class BM25Engine:
    def __init__(self, docs: list[dict]):
        self.docs = docs
        
    def search(self, query: str, *, cancel_event=None) -> dict[str, float]:
        _check_cancelled(cancel_event)
        import jieba
        query_tokens = list(jieba.cut_for_search(query))
        query_tokens = [t for t in query_tokens if len(t.strip()) > 1]
        if not query_tokens:
            query_tokens = [query]
            
        scores = {}
        for doc in self.docs:
            _check_cancelled(cancel_event)
            text = doc.get("text", doc.get("abstract_short", ""))
            terms = doc.get("ontology_terms", [])
            score = 0.0
            text_lower = text.lower()
            for token in query_tokens:
                token_lower = token.lower()
                if any(token_lower in t.lower() for t in terms):
                    score += 2.0
                count = text_lower.count(token_lower)
                score += min(count, 5) * 0.5
            if score > 0:
                scores[doc["id"]] = score
        return scores


# ─── Backward-compat standalone function (used by legacy tests) ───────────────
def bm25_score(query_tokens: list[str], doc_terms: list[str], doc_abstract: str) -> float:
    """Legacy BM25 scorer — kept for backward compatibility with existing tests."""
    score = 0.0
    text_lower = doc_abstract.lower()
    for token in query_tokens:
        token_lower = token.lower()
        if any(token_lower in t.lower() for t in doc_terms):
            score += 2.0
        count = text_lower.count(token_lower)
        score += min(count, 5) * 0.5
    return score


_DOC_VEC_CACHE = OrderedDict()
_DOC_VEC_INFLIGHT = {}
_DOC_VEC_CACHE_EPOCH = 0
_EXPLICIT_CLIENT_TOKENS: dict[int, tuple[weakref.ReferenceType, int]] = {}
_CLIENT_SEQUENCE = itertools.count(1)


def _doc_vec_cache_reset():
    global _DOC_VEC_CACHE_EPOCH
    with _CACHE_LOCK:
        _DOC_VEC_CACHE_EPOCH += 1
        _DOC_VEC_CACHE.clear()
        for event in _DOC_VEC_INFLIGHT.values():
            event.set()
        _DOC_VEC_INFLIGHT.clear()


def _client_token(client):
    identity = id(client)

    def forget(ref):
        with _CACHE_LOCK:
            current = _EXPLICIT_CLIENT_TOKENS.get(identity)
            if current and current[0] is ref:
                del _EXPLICIT_CLIENT_TOKENS[identity]

    with _CACHE_LOCK:
        entry = _EXPLICIT_CLIENT_TOKENS.get(identity)
        if entry and entry[0]() is client:
            return entry[1]
        try:
            ref = weakref.ref(client, forget)
        except TypeError:
            return None
        token = next(_CLIENT_SEQUENCE)
        _EXPLICIT_CLIENT_TOKENS[identity] = (ref, token)
        return token


def _validate_vector(raw, max_dim=4096):
    if not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= max_dim:
        return None
    try:
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in raw):
            return None
    except OverflowError:
        return None
    return tuple(raw) if any(raw) else None


def cosine_similarity(v1, v2):
    if not v1 or len(v1) != len(v2):
        return 0.0
    # Scale before multiplication to keep finite inputs finite even at float limits.
    a, b = max(map(abs, v1)), max(map(abs, v2))
    if not a or not b:
        return 0.0
    x, y = [v / a for v in v1], [v / b for v in v2]
    return math.fsum(i * j for i, j in zip(x, y)) / math.hypot(*x) / math.hypot(*y)


def _safe_endpoint(value):
    if not isinstance(value, str):
        return None
    endpoint = value.strip()
    try:
        parts = urlsplit(endpoint)
        if (parts.scheme in ("http", "https") and parts.hostname
                and parts.username is None and parts.password is None
                and not parts.query and not parts.fragment
                and not re.search(r"[\s\\?#\x00-\x1f\x7f]", endpoint)):
            _ = parts.port  # Validate the optional port before making any request.
            return endpoint.rstrip("/")
    except ValueError:
        pass
    return None


def _shared_vector(key, dim, produce, cancel_event):
    if key is None:
        return produce()
    with _CACHE_LOCK:
        epoch = _DOC_VEC_CACHE_EPOCH
        cached = _DOC_VEC_CACHE.get(key)
        if cached is not None and len(cached) == dim:
            _DOC_VEC_CACHE.move_to_end(key)
            _check_cancelled(cancel_event)
            return cached
        event = _DOC_VEC_INFLIGHT.get(key)
        owner = event is None and len(_DOC_VEC_INFLIGHT) < 64
        if owner:
            event = _DOC_VEC_INFLIGHT[key] = threading.Event()
    if event is None:
        return produce()  # Saturation must not evict another producer's registration.
    if not owner:
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            _check_cancelled(cancel_event)
            if event.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                break
        _check_cancelled(cancel_event)
        with _CACHE_LOCK:
            cached = _DOC_VEC_CACHE.get(key)
            if epoch == _DOC_VEC_CACHE_EPOCH and cached is not None and len(cached) == dim:
                _DOC_VEC_CACHE.move_to_end(key)
                _check_cancelled(cancel_event)
                return cached
        return None
    try:
        vector = produce()
        with _CACHE_LOCK:
            _check_cancelled(cancel_event)
            if vector is not None and epoch == _DOC_VEC_CACHE_EPOCH:
                _DOC_VEC_CACHE[key] = vector
                _DOC_VEC_CACHE.move_to_end(key)
                if len(_DOC_VEC_CACHE) > 256:
                    _DOC_VEC_CACHE.popitem(last=False)
        return vector
    finally:
        with _CACHE_LOCK:
            if _DOC_VEC_INFLIGHT.get(key) is event:
                del _DOC_VEC_INFLIGHT[key]
                event.set()


class VectorEngine:
    def __init__(self, docs: list[dict], client=None, *, cache_scope=None):
        self.docs = docs
        self.snap = active_snapshot()
        self.cache_scope = tuple(cache_scope) if cache_scope is not None else None
        if self.snap is not None and self.cache_scope is not None and self.cache_scope != self.snap.cache_scope:
            raise CacheScopeConflict("cache_scope_conflict")
        if client is None:
            from scripts.embedding_client import EmbeddingClient
            client = EmbeddingClient()
        self.client = client
        self._doc_vecs = {}

    def _namespace(self, endpoint):
        if self.snap is None:
            if self.cache_scope is not None:
                token = _client_token(self.client)
                if token is not None:
                    return ("explicit_test", self.cache_scope, token)
        elif endpoint:
            model, secret = self.client.model, self.client.api_key
            if all(isinstance(v, str) and v.strip() for v in (model, secret)):
                tenant = hashlib.sha256(b"pkb-vec-tenant-v1\0" + secret.encode()).hexdigest()
                return ("v2", *self.snap.cache_scope, (endpoint, model, tenant))
        return None

    def _key(self, namespace, doc_id, text):
        if not namespace:
            return None
        digest = hashlib.sha256(text.encode()).hexdigest()
        if self.snap is None:
            return (*namespace, doc_id, digest)
        state = self.snap.documents.get(doc_id, {})
        version, compile_id = state.get("doc_version_id"), state.get("compile_id")
        if state.get("status") == "compiled" and all(isinstance(s, str) and s.strip()
                                                     for s in (version, compile_id)):
            return (*namespace, doc_id, version, compile_id, digest)
        return None

    def search(self, query: str, *, cancel_event=None) -> dict[str, float]:
        _check_cancelled(cancel_event)
        if self.snap is not None:
            for doc in self.docs:
                _check_cancelled(cancel_event)
                state = self.snap.documents.get(doc["id"])
                if state is not None and any(k in doc and doc[k] != state.get(k)
                                             for k in ("doc_version_id", "compile_id")):
                    raise CacheScopeConflict("candidate_version_conflict")
        endpoint = None
        empty_base_url = False
        if type(self.client) is _CANONICAL_EMBEDDING_CLIENT:
            base_url = self.client.base_url
            empty_base_url = type(base_url) is str and base_url == ""
            endpoint = _safe_endpoint(base_url)
            if not endpoint and not empty_base_url:
                logger.warning("Embedding 服务地址不合法，已跳过向量检索")
                return {}

        def embed(text):
            _check_cancelled(cancel_event)
            try:
                raw = self.client.get_embedding(text)
            except Exception as e:
                if isinstance(e, PublishError):
                    raise
                _check_cancelled(cancel_event)
                if isinstance(e, WorkspaceCancelled):
                    raise
                raise
            _check_cancelled(cancel_event)
            return _validate_vector(raw)

        query_vec = embed(query)
        if not query_vec:
            return {}
        dim = len(query_vec)
        # An empty URL still exercises client fallback, but must not share vectors in either namespace.
        namespace = None if empty_base_url else self._namespace(endpoint)
        scores = {}
        for doc in self.docs:
            _check_cancelled(cancel_event)
            doc_id = doc["id"]
            vec = _validate_vector(doc.get("embedding"))
            if not vec or len(vec) != dim:
                text = doc.get("text", doc.get("abstract_short", ""))
                if not isinstance(text, str) or not text.strip():
                    continue
                key = self._key(namespace, doc_id, text)
                local = (key, doc_id, text, dim)
                if local not in self._doc_vecs:
                    def produce():
                        value = embed(text)
                        return value if value and len(value) == dim else None

                    self._doc_vecs[local] = _shared_vector(key, dim, produce, cancel_event)
                vec = self._doc_vecs[local]
            _check_cancelled(cancel_event)
            if vec:
                scores[doc_id] = cosine_similarity(query_vec, vec)
        return scores


def reciprocal_rank_fusion(scores1: dict[str, float], scores2: dict[str, float], k: int = 60) -> dict[str, float]:
    fused = {}
    
    def get_ranks(scores: dict[str, float]):
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return {doc_id: rank + 1 for rank, (doc_id, _) in enumerate(ranked)}
        
    rank1 = get_ranks(scores1)
    rank2 = get_ranks(scores2)
    
    all_docs = set(scores1.keys()) | set(scores2.keys())
    for doc_id in all_docs:
        r1 = rank1.get(doc_id, 1000)
        r2 = rank2.get(doc_id, 1000)
        score = 0.0
        if r1 != 1000:
            score += 1.0 / (k + r1)
        if r2 != 1000:
            score += 1.0 / (k + r2)
        fused[doc_id] = score
        
    return fused


_VALID_HISTORY_ROLES = frozenset({"user", "assistant"})


def _iter_valid_history(history):
    if not isinstance(history, list):
        return
    for turn in history:
        if not isinstance(turn, dict):
            continue
        role, content = turn.get("role"), turn.get("content")
        if (isinstance(role, str) and role in _VALID_HISTORY_ROLES
                and isinstance(content, str) and content.strip()):
            yield role, content.strip()


def _recent_user_history_query(query, history=None, *, max_turns=2, max_chars=160) -> str:
    if not isinstance(query, str) or max_turns <= 0 or max_chars <= 0:
        return ""
    seen = {query.strip()}
    prior = []
    for role, content in reversed(list(_iter_valid_history(history))):
        if role != "user" or content in seen:
            continue
        seen.add(content)
        prior.append(content[:max_chars])
        if len(prior) == max_turns:
            break
    return " ".join(prior)


def build_retrieval_query(query, history=None, *, max_turns=2, max_chars=160) -> str:
    if not isinstance(query, str) or not query.strip():
        return query
    prior = _recent_user_history_query(query, history, max_turns=max_turns, max_chars=max_chars)
    return f"{query.strip()} {prior}" if prior else query


def _normalize_layer2_history(history=None, *, max_turns=4, max_chars=200) -> tuple[tuple[str, str], ...]:
    if max_turns <= 0 or max_chars <= 0:
        return ()
    recent = list(_iter_valid_history(history))[-max_turns:]
    return tuple((role, content[:max_chars]) for role, content in recent)


def _expand_query_terms(query, ontology):
    if isinstance(ontology, dict) and ontology:
        try:
            from scripts.ontology import expand_query_with_ontology, expand_query_with_entities
            extra = expand_query_with_ontology(query, ontology.get("ontology_tree", []))
            extra += expand_query_with_entities(query, ontology.get("entity_relations", []))
            if extra:
                return query + " " + " ".join(dict.fromkeys(extra))
        except Exception:
            pass  # Optional expansion must not block plain BM25.
    return query


def _rank_layer1_ids(bm25_scores, vector_scores, top_k):
    """Preserve BM25 membership and stable ties. Vector-only hits need cosine > 0.5."""
    if bm25_scores:
        scores = bm25_scores
        if vector_scores:
            boost = {k: v for k, v in vector_scores.items() if v > 0.01}
            scores = reciprocal_rank_fusion(bm25_scores, boost)
        return sorted(bm25_scores, key=scores.get, reverse=True)[:top_k]
    scores = {k: v for k, v in vector_scores.items() if v > 0.5}
    return sorted(scores, key=scores.get, reverse=True)[:top_k]


def _layer1_filter_with_history_ids(query, index, top_k=20, ontology=None, *,
                                    history=None, cancel_event=None) -> tuple[list[dict], set[str]]:
    _check_cancelled(cancel_event)
    docs = index.get("documents", [])
    if not docs or top_k <= 0:
        return [], set()
    bm25 = BM25Engine(docs)
    options = {"cancel_event": cancel_event} if cancel_event is not None else {}
    cur_bm25 = bm25.search(_expand_query_terms(query, ontology), **options)
    vec_engine = None
    try:
        _check_cancelled(cancel_event)
        vec_engine = VectorEngine(docs)
        cur_vec = vec_engine.search(query, **options)
        _check_cancelled(cancel_event)
    except Exception as e:
        if isinstance(e, PublishError):
            raise
        _check_cancelled(cancel_event)
        if isinstance(e, WorkspaceCancelled):
            raise
        logger.warning("Embedding 不可用,Layer 1 降级为 BM25 关键词检索 (%s)", type(e).__name__)
        cur_vec = {}
    vec_degraded = not cur_vec or all(v == 0.0 for v in cur_vec.values())
    primary_ids = _rank_layer1_ids(cur_bm25, cur_vec, top_k)

    hist_query = build_retrieval_query(query, history)
    hist_ids = []
    if hist_query != query:
        hist_bm25 = bm25.search(_expand_query_terms(hist_query, ontology), **options)
        if hist_bm25:
            hist_ids = _rank_layer1_ids(hist_bm25, cur_vec, len(docs))
        elif not primary_ids and not vec_degraded and vec_engine is not None:
            try:
                hist_vec = vec_engine.search(hist_query, **options)
            except Exception as e:
                if isinstance(e, PublishError):
                    raise
                _check_cancelled(cancel_event)
                if isinstance(e, WorkspaceCancelled):
                    raise
                logger.warning("Embedding 历史查询不可用 (%s)", type(e).__name__)
                hist_vec = {}
            hist_ids = _rank_layer1_ids({}, hist_vec, len(docs))

    # Exclude the primary hits before truncation so even rank top_k + 1 is eligible.
    primary = set(primary_ids)
    new_hist_ids = [doc_id for doc_id in hist_ids if doc_id not in primary]
    tail = []
    if new_hist_ids and top_k > 1:
        slots = top_k - len(primary_ids) if len(primary_ids) < top_k else min(5, max(1, top_k // 4))
        tail = new_hist_ids[:slots]
    final_ids = primary_ids[:top_k - len(tail)] + tail
    id_to_doc = {d["id"]: d for d in docs}
    _check_cancelled(cancel_event)
    return [id_to_doc[k] for k in final_ids if k in id_to_doc], set(tail)


def layer1_filter(query: str, index: dict, top_k: int = 20,
                  ontology: dict | None = None, *, history=None, cancel_event=None) -> list[dict]:
    """当前问题优先，保留少量仅由历史召回的文档。"""
    _check_cancelled(cancel_event)
    return _layer1_filter_with_history_ids(query, index, top_k, ontology, history=history,
                                           cancel_event=cancel_event)[0]


def select_layer2_fallback(candidates, query, history=None, limit=3, ontology=None, *,
                           history_doc_ids=None) -> list[dict]:
    if not candidates or len(candidates) <= limit or limit <= 1:
        return candidates[:limit]
    head = candidates[:limit - 1]
    head_ids = {doc["id"] for doc in head}
    if history_doc_ids:
        for doc in candidates:
            if doc["id"] in history_doc_ids and doc["id"] not in head_ids:
                return head + [doc]
        return candidates[:limit]

    prior = _recent_user_history_query(query, history)
    if prior:
        bm25 = BM25Engine(candidates)
        scores = bm25.search(prior) or bm25.search(_expand_query_terms(prior, ontology))
        eligible = (d for d in candidates if d["id"] in scores and d["id"] not in head_ids)
        best = max(eligible, key=lambda d: scores[d["id"]], default=None)
        if best is not None:
            return head + [best]
    return candidates[:limit]


# ─── Layer 2：LLM 摘要相关性评分 ─────────────────────────────────────────────

SCORE_SYSTEM = """你是一个文档相关性评估专家。
对每个候选文档，基于其摘要评估与当前查询的相关性（0.0-1.0）。
结合最近对话解析代词和省略的追问。逐字复制候选的 doc_id，禁止用标题代替 doc_id。
严格 JSON 输出: {"scores": [{"doc_id": "...", "score": 0.85, "reason": "简要说明"}]}"""


# ─── Layer 2 结果缓存 (Big-Loop #5, ADR-17) ──────────────────────────────────
# 缓存按文档 ID 归并的有效分数，命中后由本次候选顺序决定同分排序。
_LAYER2_CACHE: dict[tuple, tuple[float, dict[str, float]]] = {}
_LAYER2_CACHE_TTL = 60.0
_LAYER2_CACHE_MAX = 64


def _layer2_cache_reset():
    """清空缓存(测试用)。"""
    with _CACHE_LOCK:
        _LAYER2_CACHE.clear()


def _layer2_cache_get(key):
    """命中返回 (scores),否则 None。过期自动失效。"""
    entry = _LAYER2_CACHE.get(key)
    if not entry:
        return None
    ts, scores = entry
    if time.time() - ts > _LAYER2_CACHE_TTL:
        _LAYER2_CACHE.pop(key, None)
        return None
    return scores


def _layer2_cache_put(key, scores):
    """写入缓存;超限时丢弃最旧条目。"""
    if len(_LAYER2_CACHE) >= _LAYER2_CACHE_MAX:
        # 丢最旧(按时间戳)
        oldest = min(_LAYER2_CACHE, key=lambda k: _LAYER2_CACHE[k][0])
        _LAYER2_CACHE.pop(oldest, None)
    _LAYER2_CACHE[key] = (time.time(), scores)


def _format_layer2_candidate(doc, snap):
    """Use only candidate fields and the bound in-memory summary."""
    def text(value):
        return value if isinstance(value, str) else ""

    doc_id = text(doc.get("id"))
    summaries = getattr(snap, "summaries", None)
    summary = summaries.get(doc_id) if isinstance(summaries, dict) else None
    if not isinstance(summary, dict):
        summary = {}
    title = text(doc.get("title")) or doc_id
    abstract = (text(doc.get("abstract_short")) or text(doc.get("abstract"))
                or text(summary.get("abstract")) or text(doc.get("text")))
    lines = [f"doc_id: {doc_id}", f"标题: {title}", f"摘要: {abstract}"]
    terms = doc.get("ontology_terms")
    if isinstance(terms, list):
        labels = [text(t) for t in terms if text(t)]
        if labels:
            lines.append("术语: " + "、".join(labels))
    sections = summary.get("sections", doc.get("sections"))
    if isinstance(sections, list):
        titles = [text(s.get("title")) for s in sections[:8] if isinstance(s, dict)]
        if any(titles):
            lines.append("章节: " + " | ".join(filter(None, titles)))
    return "\n".join(lines)


def _norm_label(s: str) -> str:
    cur = s
    while True:
        nxt = cur.strip().strip("[]【】《》`\"'").strip()
        if nxt == cur:
            return cur
        cur = nxt


def _resolve_layer2_scores(candidates, scores):
    cand_ids = {doc["id"] for doc in candidates}
    titles = [(doc["title"], doc["id"]) for doc in candidates
              if isinstance(doc.get("title"), str) and _norm_label(doc["title"])]
    exact_counts = Counter(t for t, _ in titles)
    norm_counts = Counter(_norm_label(t) for t, _ in titles)
    all_exact_titles, all_norm_titles = set(exact_counts), set(norm_counts)
    unique_exact_title_map = {t: doc_id for t, doc_id in titles
                              if exact_counts[t] == 1 and t not in cand_ids}
    unique_norm_title_map = {}
    for title, doc_id in titles:
        nt = _norm_label(title)
        if norm_counts[nt] == 1 and nt not in cand_ids and nt not in all_exact_titles:
            unique_norm_title_map[nt] = doc_id

    resolved = {}
    for item in scores:
        if not isinstance(item, dict) or not isinstance(item.get("doc_id"), str):
            continue
        raw_score = item.get("score")
        if isinstance(raw_score, bool):
            continue
        try:
            val = float(raw_score)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(val) or not 0.0 <= val <= 1.0:
            continue
        raw = item["doc_id"].strip()
        if not raw:
            continue
        if raw in cand_ids:
            doc_id = raw
        else:
            cleaned = _norm_label(raw)
            if not cleaned:
                continue
            if cleaned in cand_ids and raw not in all_exact_titles and cleaned not in all_norm_titles:
                doc_id = cleaned
            elif raw in unique_exact_title_map:
                doc_id = unique_exact_title_map[raw]
            elif raw not in all_exact_titles and cleaned in unique_norm_title_map:
                doc_id = unique_norm_title_map[cleaned]
            else:
                continue
        resolved[doc_id] = max(val, resolved.get(doc_id, 0.0))
    return resolved


def layer2_score(query: str, candidates: list[dict], client,
                 model: str, top_k: int = 5, *, cache_scope=None, history=None,
                 cancel_event=None) -> list[dict]:
    """Layer 2：以同一份归一化历史构建评分提示和缓存键。"""
    _check_cancelled(cancel_event)
    if not candidates:
        return []

    # 缓存 key:query + 候选 id 有序集合(top_k 变化不影响评分本身,故不进 key)
    cand_key = tuple(sorted(d["id"] for d in candidates))
    cache_key = (query, cand_key)

    snap = active_snapshot()
    if snap:
        if cache_scope is not None and tuple(cache_scope) != snap.cache_scope:
            raise CacheScopeConflict("cache_scope_conflict")
        cache_scope = snap.cache_scope
    if cache_scope is not None:
        versions = []
        for doc in candidates:
            _check_cancelled(cancel_event)
            state = snap.documents.get(doc["id"], {}) if snap else doc
            if not state.get("compile_id") or not state.get("doc_version_id") or any(
                    doc.get(k, state[k]) != state[k] for k in ("doc_version_id", "compile_id")):
                raise CacheScopeConflict("candidate_version_conflict")
            versions.append((doc["id"], state["doc_version_id"], state["compile_id"]))
        cache_key = (*cache_scope, query, tuple(sorted(versions)))
    hist_key = _normalize_layer2_history(history)
    if hist_key:
        cache_key += ("history", hist_key)
    with _CACHE_LOCK:
        resolved_scores = _layer2_cache_get(cache_key)
    _check_cancelled(cancel_event)
    if resolved_scores is None:
        parts = []
        for doc in candidates:
            _check_cancelled(cancel_event)
            parts.append(_format_layer2_candidate(doc, snap))
        docs_text = "\n---\n".join(parts)
        if hist_key:
            turns = "\n".join(f"{role}: {content}" for role, content in hist_key)
            prefix = f"最近对话上下文（仅用于解析代词/省略追问）\n{turns}\n\n当前查询: {query}"
        else:
            prefix = f"查询: {query}"
        user_prompt = f"{prefix}\n\n候选文档:\n{docs_text}"
        score_thinking = os.environ.get("SCORE_ENABLE_THINKING", "false").lower() == "true"
        options = _optional_args(llm_call_json, cancel_event=cancel_event) if cancel_event is not None else {}
        try:
            _check_cancelled(cancel_event)
            result = llm_call_json(client, model, SCORE_SYSTEM, user_prompt,
                                   enable_thinking=score_thinking, **options)
        except Exception as e:
            if isinstance(e, PublishError):
                raise
            _check_cancelled(cancel_event)
            if isinstance(e, WorkspaceCancelled):
                raise
            raise
        _check_cancelled(cancel_event)
        if not isinstance(result, dict) or not isinstance(result.get("scores"), list):
            return []
        scores = result["scores"]
        resolved_scores = _resolve_layer2_scores(candidates, scores)
        if scores and not resolved_scores:
            return []
        _check_cancelled(cancel_event)
        with _CACHE_LOCK:
            _layer2_cache_put(cache_key, resolved_scores)

    cand_order = {doc["id"]: i for i, doc in enumerate(candidates)}
    ranked = sorted(resolved_scores, key=lambda k: (-resolved_scores[k], cand_order[k]))
    return [candidates[cand_order[k]] for k in ranked[:top_k] if resolved_scores[k] >= 0.5]


# ─── Layer 3：精确回答 + 引用 ─────────────────────────────────────────────────

def load_full_text(doc_id: str) -> str:
    snap = snapshot_for(BASE_DIR)
    if snap:
        return snap.texts[doc_id][:15000]
    txt_path = RAW_DIR / f"{doc_id}.txt"
    if txt_path.exists():
        # 限制单文档最多 15000 字符（约 10K token）
        return txt_path.read_text(encoding="utf-8")[:15000]
    return ""


def load_summary_full(doc_id: str):
    snap = snapshot_for(BASE_DIR)
    if snap:
        return snap.summaries[doc_id]
    p = WIKI_DIR / f"{doc_id}.summary.yaml"
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
            return {} if loaded is None else loaded
    return {}


def _load_ontology() -> dict:
    """加载全局本体树 + 实体关系供查询扩展用(缺失/为空 → 返回空 dict,降级纯 BM25)。"""
    snap = snapshot_for(BASE_DIR)
    if snap:
        from scripts.ontology import infer_cross_doc_relations
        edges = snap.entity["edges"]
        return dict(snap.ontology, entity_relations=edges + infer_cross_doc_relations(
            edges, ontology_tree=snap.ontology["ontology_tree"]))
    if not GLOBAL_ONTOLOGY_FILE.exists():
        return {}
    try:
        with open(GLOBAL_ONTOLOGY_FILE, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        # Big-Loop #2: 并入实体级关系(Layer1 扩展用)
        ent_file = GLOBAL_ONTOLOGY_FILE.parent / "entity_relations.yaml"
        if ent_file.exists():
            try:
                with open(ent_file, "r", encoding="utf-8") as f:
                    ent = yaml.safe_load(f) or {}
                edges = list(ent.get("edges", []))
                # Loop #6: 追加跨文档推断边(经共享枢纽 + 本体父类,纯推理,不改原文件)。
                # 让现有 expand_query_with_entities 自动获得更深的邻居扩展。
                # 传 ontology_tree 启用本体父类路径(弥补实体表面术语无跨文档重合)。
                try:
                    from scripts.ontology import infer_cross_doc_relations
                    edges = edges + infer_cross_doc_relations(
                        edges, ontology_tree=data.get("ontology_tree", []),
                    )
                except Exception:
                    pass
                data["entity_relations"] = edges
            except Exception:
                pass
        return data
    except Exception:
        return {}


ANSWER_SYSTEM = """你是一个专业的技术文档助理，服务于港口智慧化与数字化转型领域。

你的回答要求：
1. 严格基于提供的文档内容，不要添加文档中没有的信息
2. 回答要准确、专业，保持原文的技术术语
3. 每个关键信息点后面必须附带引用标注，格式: [文档标题 · 章节名]
4. 正文结束后直接收尾，严禁自行在末尾列出“📎 来源”、“引用来源”或“文档 ID”汇总清单，来源信息由系统统一自动附加。

如果文档内容不足以回答问题，请在开头直接说明"现有文档中未找到充分信息"，不要编造信息或附带引用标注。"""

SOURCE_SECTION_HEADER = "📎 **引用来源:**"
CANDIDATE_SECTION_HEADER = "🔎 **检索候选（未支持上述问题，仅供参考）:**"
INSUFFICIENT_EVIDENCE_PHRASES = (
    "现有文档中未找到充分信息", "文档中未找到充分信息", "未找到充分信息", "未找到相关信息",
    "未找到相关依据", "没有找到充分信息", "没有找到相关信息", "现有文档中无相关信息",
    "现有文档中未包含", "提供的文档中未包含", "参考文档中未提及",
)
PURE_POINTER_CUES = (
    "详见", "参见", "请见", "请参阅", "请查阅", "查阅", "请参考", "请查看", "可参考", "可查看",
    "查看", "参考资料", "参考文档", "相关文档", "相关资料", "文档如下", "资料如下", "来源如下",
    "如下所示", "列示如下", "附后", "见下文", "见下", "仅供参考",
)
REFUSAL_DISCLAIMER_CUES = PURE_POINTER_CUES + (
    "主要涉及", "主要讨论", "主要介绍", "主要描述", "仅包含", "仅涉及", "仅提及", "未包含",
    "未提及", "不包含", "不涉及", "无相关", "无关", "未找到", "没有找到", "不足以回答",
    "无法确定", "无法回答",
)
FILLER_PREFIXES = (
    "抱歉", "对不起", "很抱歉", "您好", "你好", "另外", "此外", "注", "说明", "具体内容",
    "具体信息", "详细信息", "内容", "信息", "文档", "资料",
)
_SYSTEM_FOOTER = re.compile(
    r"\n\n---\n(?:" + re.escape(SOURCE_SECTION_HEADER) + "|" + re.escape(CANDIDATE_SECTION_HEADER)
    + r")(?:\n- (?:\[[^\n\]]+\]|`[^\n`]+`) 《[^\n]+》)+\s*$"
)
_INLINE_CITATION = re.compile(r"\[([^\]]+?)\s*·\s*([^\]]+)\]|(\[\d+\])")


def _format_source_lines(used_docs: list[dict]) -> list[str]:
    lines = []
    for doc in used_docs:
        doc_id = doc["id"]
        label = f"`{doc_id}`" if doc_id.isdigit() else f"[{doc_id}]"
        lines.append(f"- {label} 《{doc.get('title') or doc_id}》")
    return lines


def strip_system_source_footer(text: str) -> str:
    """只移除确切的文末系统区块，正文中的格式示例仍属于回答。"""
    return _SYSTEM_FOOTER.sub("", text)


def _extract_valid_inline_citations(text: str, used_docs: list[dict]) -> list[str]:
    valid_refs = {f"[{i + 1}]" for i in range(len(used_docs))}
    valid_titles = {d.get("title") or d["id"] for d in used_docs if d.get("title") or d.get("id")}
    return [m[0] for m in _INLINE_CITATION.finditer(text)
            if m[3] in valid_refs or (m[1] and m[1].strip() in valid_titles and m[2].strip())]


def _remove_tokens(text, tokens):
    for token in sorted(set(tokens), key=len, reverse=True):
        text = text.replace(token, "")
    return text


def _strip_citation_and_title_tokens(clause: str, used_docs: list[dict]) -> str:
    text = _remove_tokens(clause, _extract_valid_inline_citations(clause, used_docs))
    text = _remove_tokens(text, (d[k] for d in used_docs for k in ("title", "id") if d.get(k)))
    text = re.sub(r"^\s*\d+[.、)]\s*", "", text)
    return _remove_tokens(re.sub(r"[\W_]+", "", text), FILLER_PREFIXES)


def _normalize_answer(text):
    return re.sub(r"[\s*`~>#]+", "", text)


def _is_substantive_cited_clause(clause, used_docs):
    norm = _normalize_answer(clause)
    return (bool(_extract_valid_inline_citations(clause, used_docs))
            and not any(cue in norm for cue in INSUFFICIENT_EVIDENCE_PHRASES + REFUSAL_DISCLAIMER_CUES)
            and len(_strip_citation_and_title_tokens(clause, used_docs)) >= 6)


def _is_pure_pointer_or_title_clause(clause, used_docs):
    norm = _normalize_answer(clause)
    if any(cue in norm for cue in PURE_POINTER_CUES):
        remaining = _strip_citation_and_title_tokens(_remove_tokens(clause, PURE_POINTER_CUES), used_docs)
        if len(remaining) < 4:
            return True
    return (bool(_extract_valid_inline_citations(clause, used_docs))
            and not _strip_citation_and_title_tokens(clause, used_docs))


def classify_answer_evidence(answer_text: str, used_docs: list[dict] | None = None) -> str:
    """按正文和实际注入的文档分类。无候选与异常由调用方单独标记。"""
    if not answer_text or not answer_text.strip():
        return "empty_response"
    docs = used_docs or []
    norm_full = _normalize_answer(answer_text)
    clauses = [c for c in re.split(r"[。！？；\n]+", answer_text) if re.search(r"[^\W_]", c)]
    if not clauses:
        return "supported"
    lead = norm_full if len(norm_full) <= 300 else norm_full[:240]
    if any(phrase in lead for phrase in INSUFFICIENT_EVIDENCE_PHRASES):
        if any(_is_substantive_cited_clause(c, docs) for c in clauses):
            return "supported"
        return "insufficient_evidence"
    if (_extract_valid_inline_citations(answer_text, docs)
            and all(_is_pure_pointer_or_title_clause(c, docs) for c in clauses)):
        return "insufficient_evidence"
    return "supported"


def _record_evidence(output, status, docs):
    if output is not None:
        output.update(evidence_status=status, used_docs=docs)


def layer3_answer(query: str, top_docs: list[dict],
                  client, model: str, index: dict,
                  contradictions: list[dict] | None = None,
                  history: list[dict] | None = None, *, prepared_context=...,
                  suppress_empty_sources=False, status_out=None) -> str:
    """Layer 3：基于精选文档全文生成最终回答(非流式,返回完整字符串)。

    Big-Loop #5: 委派给 layer3_answer_stream 并收集,保持单一真源。
    Big-Loop #3: contradictions 携带已知矛盾对,Top 文档间有矛盾则附 ⚠️ 提示。
    Big-Loop #8: history 携带多轮对话。
    """
    return "".join(layer3_answer_stream(
        query, top_docs, client, model, index,
        contradictions=contradictions, history=history, prepared_context=prepared_context,
        suppress_empty_sources=suppress_empty_sources, status_out=status_out,
    ))


def _build_layer3_context(query, top_docs, index, history=None):
    result = _build_layer3_context_detailed(query, top_docs, index, history)
    return result[:2] if result else None


def _extract_valid_sections(summary, *, strict):
    def malformed():
        if strict and active_snapshot():
            raise PublishError("snapshot_corrupt")
        return not strict, ""

    if not isinstance(summary, dict):
        return malformed()
    sections = summary.get("sections")
    if sections is None:
        return True, ""
    if not isinstance(sections, list):
        return malformed()
    lines = []
    for section in sections:
        if (not isinstance(section, dict) or not isinstance(section.get("title"), str)
                or (section.get("page_range") is not None and not isinstance(section["page_range"], str))):
            if strict:
                return malformed()
            continue
        if len(lines) < 8:
            lines.append(f"{section['title']}({section.get('page_range') or ''})")
    return True, "章节目录: " + " | ".join(lines) if lines else ""


def _build_layer3_context_detailed(query: str, top_docs: list[dict], index: dict,
                                   history: list[dict] | None = None, *, require_nonempty_text=False):
    """Return the prompt, sources and documents actually included, or None."""
    used_docs = []
    context_parts = []
    total_chars = 0
    CHAR_BUDGET = 40000  # 约 25K token

    for doc in top_docs:
        available = CHAR_BUDGET - total_chars
        if available <= 0:
            break
        doc_id = doc["id"]
        title = doc.get("title") or doc_id
        try:
            full_text = load_full_text(doc_id)
            summary = load_summary_full(doc_id)
        except (OSError, UnicodeError, yaml.YAMLError, KeyError):
            if active_snapshot():
                raise PublishError("snapshot_corrupt") from None
            logger.warning("文档证据暂时不可读，跳过该项")
            continue

        valid, sections_info = _extract_valid_sections(summary, strict=require_nonempty_text)
        if not valid:
            continue
        header = f"【文档: {title}】\n{sections_info}\n\n"
        if require_nonempty_text:
            if not isinstance(full_text, str) or not full_text.strip():
                continue
            text_budget = available - len(header)
            if text_budget <= 0 or not full_text[:text_budget].strip():
                break
            snippet = header + full_text[:text_budget]
        else:
            snippet = (header + full_text)[:available]
        context_parts.append(snippet)
        total_chars += len(snippet)
        used_docs.append(doc)

    if not context_parts:
        return None

    context = "\n\n" + "=" * 40 + "\n\n".join(context_parts)
    history_block = ""
    recent = list(_iter_valid_history(history))[-10:]
    if recent:
        lines = [f"{'用户' if role == 'user' else '助手'}: {content}" for role, content in recent]
        history_block = "\n\n【对话历史】(用于理解追问,勿重复其中信息)\n" + "\n".join(lines)

    user_prompt = f"查询问题: {query}{history_block}\n\n参考文档:{context}"
    sources_section = f"\n\n---\n{SOURCE_SECTION_HEADER}\n" + "\n".join(_format_source_lines(used_docs))
    return user_prompt, sources_section, used_docs


def layer3_answer_stream(query: str, top_docs: list[dict],
                         client, model: str, index: dict,
                         contradictions: list[dict] | None = None,
                         history: list[dict] | None = None, *, prepared_context=...,
                         include_sources=True, suppress_empty_sources=False, status_out=None,
                         cancel_event=None, retry_after_first_token=True):
    """Layer 3 流式版(Big-Loop #5):逐 token yield 答案,末尾 yield 提示+来源。

    真流式:首 token 不等全生成(感知延迟从"总时长"降到"首 token")。
    无候选文档 → yield 提示并返回。
    Big-Loop #8: history 携带多轮对话,透传给 _build_layer3_context。
    """
    _check_cancelled(cancel_event)
    try:
        built = (_build_layer3_context_detailed(query, top_docs, index, history=history)
                 if prepared_context is ... else prepared_context)
        _check_cancelled(cancel_event)
        if built is None:
            _record_evidence(status_out, "no_candidates", [])
            yield "⚠️ 未找到相关文档，请调整查询关键词或扩充知识库。"
            return

        user_prompt, _, top_docs = built
        enable_thinking = os.environ.get("ANSWER_ENABLE_THINKING", "false").lower() == "true"
        answer_chunks = []
        options = _optional_args(llm_call_text_stream, cancel_event=cancel_event,
                                 retry_after_first_token=retry_after_first_token)
        for token in llm_call_text_stream(
            client, model, ANSWER_SYSTEM, user_prompt, enable_thinking=enable_thinking, **options,
        ):
            _check_cancelled(cancel_event)
            answer_chunks.append(token)
            yield token

        _check_cancelled(cancel_event)
        status = classify_answer_evidence("".join(answer_chunks), top_docs)
        _record_evidence(status_out, status, top_docs)
        if status == "supported":
            hint = _build_contradiction_hint(top_docs, contradictions)
            if hint:
                _check_cancelled(cancel_event)
                yield hint
        if include_sources and not (status == "empty_response" and suppress_empty_sources):
            _check_cancelled(cancel_event)
            header = CANDIDATE_SECTION_HEADER if status == "insufficient_evidence" else SOURCE_SECTION_HEADER
            yield f"\n\n---\n{header}\n" + "\n".join(_format_source_lines(top_docs))
    except Exception as e:
        if isinstance(e, PublishError):
            raise
        _check_cancelled(cancel_event)
        if isinstance(e, WorkspaceCancelled):
            raise
        _record_evidence(status_out, "error", [])
        raise


def _build_contradiction_hint(top_docs: list[dict],
                              contradictions: list[dict] | None) -> str:
    """构建 ⚠️ 矛盾提示块。无矛盾/contradictions 为空 → 返回空串(无提示)。

    懒导入 scripts.consistency 避免无矛盾场景的加载开销;
    contradictions 非 None 时直接用(供测试注入,不读文件)。
    """
    if not top_docs:
        return ""
    top_ids = [d.get("id") for d in top_docs if d.get("id")]
    if not top_ids:
        return ""
    try:
        from scripts.consistency import (
            contradictions_for_docs, extract_effective_contradictions, load_contradictions,
        )
        if contradictions is None:
            contradictions = [] if active_snapshot() else extract_effective_contradictions(load_contradictions())
    except Exception:
        return ""
    hits = contradictions_for_docs(top_ids, contradictions)
    if not hits:
        return ""
    lines = ["", "---", "⚠️ **知识库内存在不一致** — 以下文档对同一事实有冲突论断,请注意甄别:"]
    for c in hits:
        a = c.get("doc_a", "?")
        b = c.get("doc_b", "?")
        point = c.get("conflict_point", "未指明")
        chain = c.get("reasoning_chain", "")
        conf = c.get("confidence", 0.0)
        lines.append(f"- `{a}` ↔ `{b}` · 冲突点: {point} (置信度 {conf:.2f})")
        if chain:
            lines.append(f"  推理链: {chain}")
    return "\n".join(lines) + "\n"


# ─── 主检索流程 ──────────────────────────────────────────────────────────────

def search(query: str, client, verbose: bool = True, *, used_docs_out=None,
           evidence_status_out=None, suppress_empty_sources=False) -> str:
    if not active_snapshot():
        standalone = snapshot_for(BASE_DIR)
        if standalone:
            from scripts.logger import bind_log_directory
            from scripts.consistency import audit_context
            with bind_snapshot(standalone), bind_log_directory(standalone.base / "wiki"), audit_context(
                    base=standalone.base):
                return search(query, client, verbose, used_docs_out=used_docs_out,
                              evidence_status_out=evidence_status_out,
                              suppress_empty_sources=suppress_empty_sources)
    search_model = os.environ.get("SEARCH_MODEL", "gpt-4o")

    # 加载全局索引
    _record_evidence(evidence_status_out, "no_candidates", [])
    if used_docs_out is not None:
        used_docs_out.clear()
    snap = active_snapshot()
    if (snap and not snap.index["documents"]) or (not snap and not INDEX_FILE.exists()):
        return "⚠️ 知识库索引为空，请先运行 ingest.py 和 compile.py。"
    if snap:
        index = snap.index
    else:
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            index = yaml.safe_load(f) or {"documents": []}

    if not index.get("documents"):
        return "⚠️ 知识库中暂无文档。"

    if verbose:
        print(f"\n🔍 查询: {query}")
        print(f"📚 知识库文档总数: {len(index['documents'])}")

    # Big-Loop #1: 加载全局本体做查询扩展(缺失则降级纯 BM25)
    ontology = _load_ontology()

    # Layer 1
    candidates = layer1_filter(query, index, top_k=20, ontology=ontology)
    if verbose:
        print(f"[Layer 1] BM25 筛选: {len(candidates)} 篇候选文档")

    if not candidates:
        return "⚠️ 没有找到与查询相关的文档。请尝试更换关键词。"

    # Layer 2
    top_docs = layer2_score(query, candidates, client, search_model, top_k=5)
    if verbose:
        print(f"[Layer 2] LLM 精选: {len(top_docs)} 篇高相关文档")
        for d in top_docs:
            print(f"  ✓ {d['id']}: {d.get('title','')}")

    if not top_docs:
        top_docs = select_layer2_fallback(candidates, query, limit=3, ontology=ontology)

    # Layer 3
    if verbose:
        print("[Layer 3] 生成精确回答...")
    context = _build_layer3_context_detailed(query, top_docs, index, require_nonempty_text=True)
    top_docs = context[2] if context else []
    if used_docs_out is not None:
        used_docs_out.extend(top_docs)
    options = dict(prepared_context=context, suppress_empty_sources=suppress_empty_sources,
                   status_out=evidence_status_out)
    if snap:
        from scripts.consistency import load_contradictions, extract_effective_contradictions
        answer = "".join(layer3_answer_stream(query, top_docs, client, search_model, index,
            contradictions=extract_effective_contradictions(load_contradictions()), **options))
    else:
        answer = layer3_answer(query, top_docs, client, search_model, index, **options)

    from scripts.logger import _DEFAULT_GLOBAL_LOGGER, _log_directory, bind_log_directory, global_logger
    used_docs = ", ".join(d["id"] for d in top_docs)
    default = global_logger is _DEFAULT_GLOBAL_LOGGER
    scope = (bind_log_directory(snap.base / "wiki")
             if snap and default and _log_directory.get() is None else nullcontext())
    with scope:
        if snap:
            directory = _log_directory.get() if default else None
            actual_path = directory / "log.md" if directory is not None else global_logger.log_file
            check_output(snap.base, actual_path)
        global_logger.log(action="search", target=query, details=f"Used docs: {used_docs}")

    return answer


# ─── 入口 ────────────────────────────────────────────────────────────────────

def main():
    # 加载 .env
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k.strip().upper() in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "SEARCH_MODEL",
                                        "SCORE_ENABLE_THINKING", "ANSWER_ENABLE_THINKING"}:
                    os.environ.setdefault(k.strip(), v.strip())

    client = get_llm_client()

    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
        result = search(query, client)
        print(f"\n{'='*60}\n{result}\n{'='*60}")
    else:
        # 交互模式
        print("🧠 知识库检索系统（输入 'quit' 退出）")
        print("─" * 50)
        while True:
            try:
                query = input("\n❓ 请输入问题: ").strip()
                if query.lower() in ("quit", "exit", "q", "退出"):
                    print("再见！")
                    break
                if not query:
                    continue
                result = search(query, client)
                print(f"\n{'─'*50}\n{result}\n{'─'*50}")
            except KeyboardInterrupt:
                print("\n已退出。")
                break


if __name__ == "__main__":
    main()
