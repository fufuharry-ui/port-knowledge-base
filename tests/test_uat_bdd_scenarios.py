"""UAT 场景固化测试(4A·DDD·BDD·TDD 方法论)。

来源:2026-11-20/21 真实栈 UAT 发现的缺陷,按"先写失败测试→实现→回归"固化。
每个测试用 Given/When/Then 业务语言书写,同时服务:
  - 新能力检查(UAT 缺陷不回归)
  - 原有逻辑保持(接口形状、报告路径、CLI 行为不变)

场景清单(与 docs/dev/uat/UAT-2026-11-21-4a-bdd-tdd.md 追踪表一一对应):
  场景A  知识库健康检查在 Windows 中文控制台可用(反向场景,GBK stdout 不得 500)
  场景D  健康检查不重复调用 LLM(响应计数与 lint 报告必须一致,不双倍计费)
"""

import io
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

import scripts.logger as logger_mod
from scripts.lint import Linter


@pytest.fixture(autouse=True)
def isolated_lint_log(tmp_path, monkeypatch):
    (tmp_path / "wiki").mkdir(exist_ok=True)
    repo_log = Path(__file__).resolve().parents[1] / "wiki" / "log.md"
    before = sha256(repo_log.read_bytes()).hexdigest()
    monkeypatch.setattr(logger_mod, "global_logger", logger_mod.ActivityLogger(tmp_path / "wiki"))
    yield
    assert sha256(repo_log.read_bytes()).hexdigest() == before, "巡检测试改写了仓库 wiki/log.md"


# ─── 场景A(反向场景):GBK 控制台不得导致 lint 500 ────────────────────────────

@patch("api.main.Linter")
def test_bdd_lint_survives_gbk_console(mock_linter_cls, tmp_path, monkeypatch):
    """场景A:知识库健康检查在 Windows 中文控制台可用。

    Given 服务端标准输出是 GBK 编码(Windows 中文控制台默认,codepage 936)
      且 Linter.run_lint 会向标准输出打印含 emoji(🔍/✅)的进度信息
    When  用户调用 POST /api/v1/lint
    Then  返回 200 {"status": "success"}
      且不抛出 UnicodeEncodeError(不得以 500 失败)

    依据:2026-11-20 UAT 实测 /api/v1/lint 500,根因为 run_lint 的 emoji print
    在 GBK stdout 下抛 UnicodeEncodeError。修复=API 层 redirect_stdout 吞掉
    控制台输出;本测试以 GBK+strict 包装 stdout 复现该环境。
    """
    from scripts.lint import Linter as RealLinter

    inst = mock_linter_cls.return_value
    inst.base_dir = tmp_path
    inst.wiki_dir = tmp_path / "wiki"
    inst.meta_dir = tmp_path / "meta"
    inst.detect_orphan_pages.return_value = []
    inst.detect_missing_concepts.return_value = []
    inst.detect_contradictions.return_value = []
    # run_lint 用真实实现(打印 emoji 的那一份),检测方法走桩;
    # 端点会复用检测结果传入 kwargs,原样透传给真实实现
    inst.run_lint.side_effect = lambda **kw: RealLinter.run_lint(inst, **kw)

    # 复现 Windows 中文控制台:GBK 编码、严格错误策略
    gbk_buffer = io.BytesIO()
    gbk_stdout = io.TextIOWrapper(gbk_buffer, encoding="gbk", errors="strict")
    monkeypatch.setattr("sys.stdout", gbk_stdout)

    from api.main import create_app
    from fastapi.testclient import TestClient
    test_client = TestClient(create_app(allow_unmanaged=True))
    with patch("api.main.get_llm_client"):
        response = test_client.post("/api/v1/lint")

    assert response.status_code == 200, (
        f"GBK 控制台下调 lint 失败: {response.status_code} {response.text[:200]}"
    )
    assert response.json()["status"] == "success"


# ─── 场景D:run_lint 复用已计算结果,不重复调用 LLM ───────────────────────────

def test_bdd_run_lint_reuses_provided_findings(tmp_path, monkeypatch):
    """场景D:健康检查不重复调用 LLM。

    Given 调用方(POST /api/v1/lint)已经算得 orphans/missing/contradictions
    When  以这些结果调用 run_lint(orphans=..., missing=..., contradictions=...)
    Then  报告按给定结果生成
      且 不再调用 get_llm_client(不双倍 LLM 计费、不双倍延迟)
      且 响应计数与 lint 报告内容一致

    依据:2026-11-20 UAT 实测 lint 全程约 2 分钟——端点与 run_lint 各做一次
    矛盾检测 LLM 调用;两次结果还可能不一致(报告 vs 响应)。
    """
    linter = Linter(base_dir=str(tmp_path))
    (tmp_path / "wiki").mkdir(exist_ok=True)

    # 若重复调用 LLM,这里会爆炸 → 测试失败
    monkeypatch.setattr(
        "scripts.lint.get_llm_client",
        lambda: (_ for _ in ()).throw(AssertionError("不应再次调用 get_llm_client")),
    )

    linter.run_lint(orphans=["doc_A"], missing=["概念X"], contradictions=[
        {"docs": ["doc_A", "doc_B"], "conflict": "延迟口径不一致"},
    ])

    import datetime
    report_path = tmp_path / "wiki" / f"lint_report_{datetime.datetime.now().strftime('%Y%m%d')}.md"
    assert report_path.exists(), "lint 报告未生成"
    report = report_path.read_text(encoding="utf-8")
    assert "## 孤立页面检测 (1 个)" in report
    assert "## 概念缺失检测 (1 个)" in report
    assert "## 矛盾与陈旧检查 (1 处)" in report
    assert "延迟口径不一致" in report


def test_bdd_run_lint_backward_compatible_without_args(tmp_path, monkeypatch):
    """场景D 保持项:run_lint() 无参调用行为不变(CLI 与旧调用方兼容)。

    Given 不传任何结果(旧调用方式,如 scripts/lint.py CLI 直跑)
    When  调用 run_lint()
    Then  自行完成检测;LLM 不可用时内部降级,报告仍生成,不向外抛异常
    """
    linter = Linter(base_dir=str(tmp_path))
    (tmp_path / "wiki").mkdir(exist_ok=True)
    (tmp_path / "wiki/index.yaml").write_text("documents: [{id: A}, {id: B}]")
    monkeypatch.setattr(
        "scripts.lint.get_llm_client",
        lambda: (_ for _ in ()).throw(RuntimeError("模拟无 API Key")),
    )
    linter.run_lint()  # 不得抛异常

    import datetime
    report_path = tmp_path / "wiki" / f"lint_report_{datetime.datetime.now().strftime('%Y%m%d')}.md"
    assert report_path.exists()
    assert "LLM 调用失败" in report_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("docs", ["[]", "[{id: A}]"])
def test_bdd_insufficient_docs_before_key(tmp_path, docs):
    (tmp_path / "wiki/index.yaml").write_text("documents: " + docs)
    with patch("scripts.lint.get_llm_client") as init:
        report = Linter(tmp_path).run_lint()
    init.assert_not_called()
    assert report["contradictions_status"] == "skipped_insufficient_docs"
    if docs == "[]":
        assert report["orphans_count"] == 0 and report["orphans_status"] == "completed"
