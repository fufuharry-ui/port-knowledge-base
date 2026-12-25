"""
scripts/compile.py — LLM 编译脚本
对已摄入（status=raw）的文档进行 LLM 编译：
  Step A: 生成结构化摘要 (wiki/{doc_id}.summary.yaml)
  Step B: 抽取本体关键词 (meta/ontology/{doc_id}.ontology.yaml)
  Step C: 更新全局索引 (wiki/index.yaml)
  Step D: 触发关系检测 (调用 relate.py)

用法:
  python scripts/compile.py              # 编译所有 status=raw 的文档
  python scripts/compile.py doc_id      # 编译指定文档

依赖环境变量（在 .env 文件中配置）:
  OPENAI_API_KEY      — OpenAI API Key
  OPENAI_BASE_URL     — 可选，用于 API 代理或本地兼容服务
  COMPILE_MODEL       — 摘要编译模型，默认 gpt-4o
  ONTOLOGY_MODEL      — 本体抽取模型，默认 gpt-4o-mini
"""

import json
import os
import sys

# Transaction workers must receive the parent's permission after RUNNING is durable.
# At parent death the private pipe reaches EOF, including before this module starts.
if __name__ == "__main__" and "pkb_compile_start_pipe" in sys._xoptions:
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit(1)

import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.publish_binding import guard_writer

if __package__:
    from . import relate
    from .model_errors import is_quota_error
    from .ontology import merge_ontology_nodes
else:  # python scripts/compile.py <doc_id>
    import relate
    from model_errors import is_quota_error
    from ontology import merge_ontology_nodes

# ─── 路径配置 ───────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent.parent
RAW_DIR = BASE_DIR / "raw"
WIKI_DIR = BASE_DIR / "wiki"
META_DIR = BASE_DIR / "meta"
ONTOLOGY_DIR = META_DIR / "ontology"
INDEX_FILE = WIKI_DIR / "index.yaml"
GLOBAL_ONTOLOGY_FILE = ONTOLOGY_DIR / "global_ontology.yaml"

TZ_CST = timezone(timedelta(hours=8))


# ─── LLM 客户端 ──────────────────────────────────────────────────────────────

def _load_env():
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k.strip() in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "COMPILE_MODEL",
                                  "RELATE_MODEL", "ONTOLOGY_MODEL", "COMPILE_ENABLE_THINKING",
                                  "RELATE_ENABLE_THINKING"}:
                    os.environ.setdefault(k.strip(), v.strip())

def get_llm_client():
    """初始化 OpenAI 客户端，支持自定义 base_url"""
    try:
        from openai import OpenAI
    except ImportError:
        raise RuntimeError("请安装 openai: pip install openai")

    _load_env()

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "未找到 OPENAI_API_KEY。请在 知识库研究/.env 中配置:\n"
            "OPENAI_API_KEY=sk-..."
        )
    base_url = os.environ.get("OPENAI_BASE_URL")
    # Application retry loop below owns the budget (including structured 429 decisions).
    return OpenAI(api_key=api_key, base_url=base_url, max_retries=0)


def llm_call(client, model: str, system: str, user: str,
             retries: int = 3) -> dict:
    """调用 LLM 并解析 JSON 响应，内置重试逻辑"""
    thinking = os.environ.get("COMPILE_ENABLE_THINKING", "false").strip().lower() == "true"
    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model=model,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.2,
                extra_body={"enable_thinking": thinking},
            )
            return json.loads(resp.choices[0].message.content)
        except Exception as e:
            if is_quota_error(e) or attempt == retries - 1:
                raise
            print(f"  [WARN] {type(e).__name__}，准备重试 {attempt+1}/{retries}...")
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("LLM 调用失败，已达最大重试次数")


# ─── Step A：摘要编译 ────────────────────────────────────────────────────────

SUMMARY_SYSTEM = """你是一个技术文档情报分析师，专注于港口智慧化与数字化转型领域。
请以 JSON 格式输出结构化摘要，严格遵守 schema，不要输出 schema 以外的字段。
所有文本字段使用文档的原始语言（中文文档用中文，英文文档用英文）。"""

SUMMARY_SCHEMA = """{
  "abstract": "200-500字的结构化摘要，涵盖文档核心论点和主要结论",
  "key_points": ["核心论点1", "核心论点2"],
  "sections": [
    {"title": "章节标题", "summary": "章节摘要（50-100字）", "page_range": "起始页-结束页"}
  ],
  "document_type": "technical_spec|research_paper|report|standard|meeting_minutes|other",
  "writing_style": {
    "tone": "formal-technical|informal|academic|policy|other",
    "typical_patterns": ["典型句式1", "典型句式2"],
    "key_terminology": {"术语": 出现次数}
  }
}"""


@guard_writer
def compile_summary(client, doc_id: str, text: str, model: str) -> dict:
    print(f"  [Step A] 生成结构化摘要 (模型: {model})...")
    # 长文档截断（保留前 6W 字符，约对应 40K token）
    truncated = text[:60000]
    if len(text) > 60000:
        print(f"  [WARN] 文档过长，截断至 60000 字符（原始 {len(text)}）")

    user_prompt = f"请分析以下文档，输出符合 schema 的结构化摘要。\n\nJSON Schema:\n{SUMMARY_SCHEMA}\n\n文档内容:\n{truncated}"
    result = llm_call(client, model, SUMMARY_SYSTEM, user_prompt)

    # 写入 wiki/
    WIKI_DIR.mkdir(exist_ok=True)
    summary_data = {
        "doc_id": doc_id,
        "compiled_at": datetime.now(TZ_CST).isoformat(),
        **result,
    }
    out_path = WIKI_DIR / f"{doc_id}.summary.yaml"
    with open(out_path, "w", encoding="utf-8") as f:
        yaml.dump(summary_data, f, allow_unicode=True, sort_keys=False)
    print(f"  [OK] 摘要已写入: {out_path.name}")
    return summary_data


# ─── Step B：本体抽取 ────────────────────────────────────────────────────────

ONTOLOGY_SYSTEM = """你是一个领域知识本体工程师。请从文档中抽取专业术语并构建本体树节点。
参考现有本体进行归类，若无合适父类则创建新父类（最多追溯2层）。
confidence < 0.75 的术语请不要输出。输出 JSON，严格遵守 schema。"""

ONTOLOGY_SCHEMA = """{
  "ontology_nodes": [
    {
      "term": "专业术语",
      "parent": "直接父类（必填）",
      "grandparent": "祖父类（可选，若父类已存在于本体树则不需要）",
      "definition": "在本文档上下文中的定义（50字以内）",
      "is_new_node": true
    }
  ]
}"""


V2_ONTOLOGY_SCHEMA = """{
  "ontology_nodes": [
    {
      "term": "专业术语",
      "parent": "直接父类（若为顶级分类可填 null）",
      "grandparent": "祖父类（可选，若父类已存在于本体树则不需要）",
      "definition": "在本文档上下文中的定义（50字以内）",
      "is_new_node": true
    }
  ]
}"""


class OntologyValidationError(ValueError):
    pass


def _parse_v2_opt_label(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise OntologyValidationError("invalid_ontology")
    label = value.strip()
    return None if label.lower() in ("", "none", "null") else label


def _load_existing_ontology_nodes():
    data = _load_yaml(GLOBAL_ONTOLOGY_FILE, {})
    nodes = {}
    stack = [(row, None) for row in data.get("ontology_tree", [])]
    while stack:
        row, container = stack.pop()
        term = row["term"]
        if term in nodes:
            raise OntologyValidationError("invalid_ontology")
        nodes[term] = {"parent": row.get("parent", container), "definition": row.get("definition", "")}
        stack.extend((child, term) for child in row.get("children", []))
    return nodes


def _load_prev_self_ontology_nodes():
    return _load_yaml(ONTOLOGY_DIR / "_prev_self.yaml", {}).get("nodes", {})


def _normalize_v2_ontology_nodes(result, existing_nodes, prev_self_nodes=None) -> tuple[list[dict], list[str]]:
    """Resolve document conflicts before aligning references to other owners."""
    if not isinstance(result, dict) or not isinstance(result.get("ontology_nodes"), list):
        raise OntologyValidationError("invalid_ontology")

    # 1A. Merge only compatible assertions from this extraction.
    raw_by_term = {}
    for raw in result["ontology_nodes"]:
        if not isinstance(raw, dict) or raw.get("children", []) != []:
            raise OntologyValidationError("invalid_ontology")
        term = raw.get("term")
        definition = raw.get("definition")
        if definition is None:
            definition = ""
        if not isinstance(term, str) or not term.strip() or not isinstance(definition, str):
            raise OntologyValidationError("invalid_ontology")
        term = term.strip()
        parent = _parse_v2_opt_label(raw.get("parent"))
        grand = _parse_v2_opt_label(raw.get("grandparent"))
        if parent == term:
            parent = grand = None
        if grand in {term, parent}:
            grand = None
        old = raw_by_term.get(term)
        if old:
            if (old["parent"] != parent
                    or definition and old["definition"] and definition != old["definition"]
                    or grand and old["grandparent"] and grand != old["grandparent"]):
                raise OntologyValidationError("invalid_ontology")
            definition = definition or old["definition"]
            grand = grand or old["grandparent"]
        raw_by_term[term] = dict(parent=parent, definition=definition, grandparent=grand)

    # 1B. An existing definition stays attributed to its owners. Only a
    # matching previous co-owner can assert the same non-empty definition.
    explicit_terms = sorted(raw_by_term)
    prev_self = prev_self_nodes or {}
    nodes_by_term, grandparent_hints = {}, {}
    for term in explicit_terms:
        entry = raw_by_term[term]
        parent, grand, definition = entry["parent"], entry["grandparent"], entry["definition"]
        if term in existing_nodes:
            existing = existing_nodes[term]
            parent, grand = existing["parent"], None
            prev = prev_self.get(term)
            if existing["definition"] and not (
                prev and prev["parent"] == parent and prev["definition"] == existing["definition"] == definition
            ):
                definition = ""
        elif parent in existing_nodes:
            grand = None
        nodes_by_term[term] = dict(term=term, parent=parent, definition=definition)
        if parent is not None and parent not in existing_nodes and grand is not None:
            grandparent_hints.setdefault(parent, set()).add(grand)

    # 2. Materialize missing ancestors only up to the external boundary.
    pending_grandparents = {parent: min(hints) for parent, hints in grandparent_hints.items()}
    pending = [row["parent"] for row in nodes_by_term.values()]
    while pending:
        parent = pending.pop()
        if parent is None or parent in existing_nodes or parent in nodes_by_term:
            continue
        grand = pending_grandparents.get(parent)
        nodes_by_term[parent] = dict(term=parent, parent=grand, definition="")
        pending.append(grand)

    # 3. Each node has at most one outgoing edge. Cut the least term of each cycle.
    done = set()
    for term in sorted(nodes_by_term):
        path, positions = [], {}
        while term is not None and term not in existing_nodes and term not in done:
            if term in positions:
                pivot = min(path[positions[term]:])
                nodes_by_term[pivot]["parent"] = None
                break
            positions[term] = len(path)
            path.append(term)
            term = nodes_by_term[term]["parent"]
        done.update(path)

    # 4. Memoize depths iteratively, including very long model-generated paths.
    depths = {}
    for term in nodes_by_term:
        path = []
        while term not in depths:
            path.append(term)
            term = nodes_by_term[term]["parent"]
            if term is None or term in existing_nodes:
                break
        depth = -1 if term is None or term in existing_nodes else depths[term]
        for name in reversed(path):
            depth += 1
            depths[name] = depth
    order = sorted(nodes_by_term, key=lambda name: (depths[name], name))
    return [nodes_by_term[name] for name in order], explicit_terms


@guard_writer
def compile_ontology(client, doc_id: str, text: str,
                     summary: dict, model: str) -> dict:
    print(f"  [Step B] 抽取本体关键词 (模型: {model})...")

    # 读取现有全局本体（简化版，只取 term 列表）
    v2 = "pkb_v2" in sys._xoptions
    existing = _load_existing_ontology_nodes() if v2 else {}
    existing_terms = sorted(existing) if v2 else _get_existing_terms()
    schema = V2_ONTOLOGY_SCHEMA if v2 else ONTOLOGY_SCHEMA
    ontology_hint = "现有本体术语（优先归类）: " + ", ".join(existing_terms[:50])

    # 使用摘要+关键词作为输入（节省 token）
    doc_context = (
        f"文档摘要: {summary.get('abstract', '')}\n"
        f"核心论点: {'; '.join(summary.get('key_points', []))}"
    )

    user_prompt = (
        f"{ontology_hint}\n\n{doc_context}\n\n"
        f"JSON Schema:\n{schema}"
    )
    result = llm_call(client, model, ONTOLOGY_SYSTEM, user_prompt)

    # 写入 meta/ontology/
    ONTOLOGY_DIR.mkdir(parents=True, exist_ok=True)
    if v2:
        nodes, explicit_terms = _normalize_v2_ontology_nodes(result, existing, _load_prev_self_ontology_nodes())
        file_payload = {"doc_id": doc_id, "extracted_at": datetime.now(TZ_CST).isoformat(),
                        "ontology_nodes": nodes}
        with (ONTOLOGY_DIR / f"{doc_id}.ontology.yaml").open("w", encoding="utf-8") as f:
            yaml.safe_dump(file_payload, f, allow_unicode=True, sort_keys=False)
        _update_global_ontology(nodes)
        return {**file_payload, "_explicit_terms": explicit_terms}

    ontology_data = {
        "doc_id": doc_id,
        "extracted_at": datetime.now(TZ_CST).isoformat(),
        **result,
    }
    out_path = ONTOLOGY_DIR / f"{doc_id}.ontology.yaml"
    with open(out_path, "w", encoding="utf-8") as f:
        yaml.dump(ontology_data, f, allow_unicode=True, sort_keys=False)

    # 更新全局本体
    _update_global_ontology(result.get("ontology_nodes", []))
    print(f"  [OK] 本体已写入: {out_path.name}")
    return ontology_data


def _get_existing_terms() -> list[str]:
    """从全局本体树中提取所有 term"""
    if not GLOBAL_ONTOLOGY_FILE.exists():
        return []
    with open(GLOBAL_ONTOLOGY_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    terms = []
    def _collect(nodes):
        for node in nodes:
            terms.append(node.get("term", ""))
            _collect(node.get("children", []))
    _collect(data.get("ontology_tree", []))
    return [t for t in terms if t]


@guard_writer
def _update_global_ontology(new_nodes: list):
    """将新节点合并到全局本体为**真树**(消除顶层孤儿)。

    Big-Loop #1 修正:旧实现把每个新节点都 extend 到 ontology_tree 顶层,
    只留 parent 标签但不真正挂到父节点下 → 产生大量顶层孤儿与悬空 parent 引用。
    现改用 scripts.ontology.merge_ontology_nodes 做真树插入(parent 在树中
    则挂其 children;parent 缺失但 grandparent 在则建中间父节点)。
    """
    if not GLOBAL_ONTOLOGY_FILE.exists():
        return
    with open(GLOBAL_ONTOLOGY_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    tree = data.setdefault("ontology_tree", [])
    added = merge_ontology_nodes(tree, new_nodes)

    if added:
        data["last_updated"] = datetime.now(TZ_CST).isoformat()
        data["total_nodes"] = data.get("total_nodes", 0) + added
        with open(GLOBAL_ONTOLOGY_FILE, "w", encoding="utf-8") as f:
            yaml.dump(data, f, allow_unicode=True, sort_keys=False)
        print(f"  [OK] 全局本体新增 {added} 个节点(真树合并)")


# ─── Step C：更新全局索引 ────────────────────────────────────────────────────

@guard_writer
def update_index(doc_id: str, meta: dict, summary: dict, ontology: dict):
    print("  [Step C] 更新全局索引...")
    index = _load_yaml(INDEX_FILE, {"documents": []})

    # 移除旧记录（重新编译时）
    index["documents"] = [d for d in index["documents"] if d["id"] != doc_id]

    abstract = summary.get("abstract", "")
    abstract_short = abstract[:100] + ("..." if len(abstract) > 100 else "")
    if "pkb_v2" in sys._xoptions and "_explicit_terms" in ontology:
        ontology_terms = list(ontology["_explicit_terms"])
    else:
        ontology_terms = [n["term"] for n in ontology.get("ontology_nodes", [])]

    index["documents"].append({
        "id": doc_id,
        "title": meta.get("title", doc_id),
        "ingested_at": meta.get("ingested_at", ""),
        "source_type": meta.get("source_type", ""),
        "abstract_short": abstract_short,
        "ontology_terms": ontology_terms,
        "document_type": summary.get("document_type", "other"),
        "file_hash": meta.get("file_hash", ""),
    })

    with open(INDEX_FILE, "w", encoding="utf-8") as f:
        yaml.dump(index, f, allow_unicode=True, sort_keys=False)
    print(f"  [OK] 索引已更新，当前共 {len(index['documents'])} 篇文档")
    return index


# ─── 辅助函数 ────────────────────────────────────────────────────────────────

def _load_yaml(path: Path, default) -> dict:
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or default
    return default


@guard_writer
def _update_meta_status(doc_id: str, status: str, error: str = "", *, error_code=None):
    meta_path = RAW_DIR / f"{doc_id}.meta.yaml"
    if meta_path.exists():
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        meta["status"] = status
        meta["error_message"] = error
        if error_code is None:
            meta.pop("error_code", None)
        else:
            meta["error_code"] = error_code
        with open(meta_path, "w", encoding="utf-8") as f:
            yaml.dump(meta, f, allow_unicode=True, sort_keys=False)


def get_raw_doc_ids(filter_status: str = "raw") -> list[str]:
    """获取指定状态的所有文档 ID"""
    if not RAW_DIR.exists():
        return []
    ids = []
    for meta_file in sorted(RAW_DIR.glob("*.meta.yaml")):
        with open(meta_file, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        if meta.get("status") == filter_status:
            ids.append(meta["id"])
    return ids


# ─── 核心编译流程 ────────────────────────────────────────────────────────────

@contextmanager
def timed_step(stage):
    start = time.perf_counter()
    try:
        yield
    finally:
        print(f"  [TIME] {stage} {time.perf_counter() - start:.3f}s")


@guard_writer
def compile_doc(doc_id: str, client, compile_model: str,
                ontology_model: str, *, relate_model: str | None = None) -> bool:
    """编译单个文档，返回是否成功"""
    print(f"\n{'='*50}")
    print(f"[COMPILE] 开始编译: {doc_id}")

    # 读取原始文本
    txt_path = RAW_DIR / f"{doc_id}.txt"
    meta_path = RAW_DIR / f"{doc_id}.meta.yaml"
    if not txt_path.exists():
        print(f"  [ERROR] 找不到原始文本: {txt_path}")
        return False

    text = txt_path.read_text(encoding="utf-8")
    meta = _load_yaml(meta_path, {})

    # 标记为编译中
    _update_meta_status(doc_id, "compiling")

    try:
        with timed_step("A summary"):
            summary = compile_summary(client, doc_id, text, compile_model)
        with timed_step("B ontology"):
            ontology = compile_ontology(client, doc_id, text, summary, ontology_model)
        with timed_step("C index"):
            index = update_index(doc_id, meta, summary, ontology)
        with timed_step("D relations"):
            if relate_model is None:
                relate_model = os.environ.get("RELATE_MODEL", "gpt-4o")
            relate.relate_doc(doc_id, client, relate_model, index=index, summary=summary)

        _update_meta_status(doc_id, "compiled")
        print(f"[DONE] {doc_id} 编译完成 ✅")
        return True

    except Exception as e:
        diagnostic = "insufficient_quota" if is_quota_error(e) else str(e)
        print(f"[ERROR] {doc_id} 编译失败: {diagnostic}")
        if "pkb_v2" in sys._xoptions and isinstance(e, OntologyValidationError):
            _update_meta_status(doc_id, "error", diagnostic, error_code="invalid_ontology")
        else:
            _update_meta_status(doc_id, "error", diagnostic)
        return False


# ─── 入口 ────────────────────────────────────────────────────────────────────

@guard_writer
def main():
    _load_env()
    compile_model = os.environ.get("COMPILE_MODEL", "gpt-4o")
    ontology_model = os.environ.get("ONTOLOGY_MODEL", "gpt-4o-mini")

    client = get_llm_client()

    if len(sys.argv) > 1:
        doc_ids = sys.argv[1:]
    else:
        doc_ids = get_raw_doc_ids("raw")
        if not doc_ids:
            print("没有待编译的文档（status=raw）。请先运行 ingest.py。")
            return

    print(f"待编译文档数: {len(doc_ids)}")
    success, failed = 0, 0
    for doc_id in doc_ids:
        if compile_doc(doc_id, client, compile_model, ontology_model):
            success += 1
        else:
            failed += 1

    print(f"\n{'='*50}")
    print(f"✅ 编译完成: 成功 {success} 篇，失败 {failed} 篇")
    if failed:
        print("💡 失败文档可通过 python scripts/compile.py <doc_id> 单独重试")
        return 1
    return 0


if __name__ == "__main__":
    if "pkb_compile_start_pipe" in sys._xoptions:
        from api.publish_engine import controlled_worker
        with controlled_worker(BASE_DIR, sys.argv[1:], globals(), relate):
            sys.exit(main())
    else:
        sys.exit(main())
