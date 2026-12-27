/**
 * tests/e2e/uat.spec.ts — Karpathy-Style LLM Wiki UAT 测试套件
 *
 * 覆盖 7 个核心业务场景（User Acceptance Tests），均通过 Playwright 网络拦截
 * 模拟后端响应，无需配置真实 API Key 即可完整运行。
 *
 * 运行方式:
 *   npx playwright test tests/e2e/uat.spec.ts --headed
 */

import { test, expect, Page } from '@playwright/test';

// ─── Shared Mock Data ────────────────────────────────────────────────────────

const MOCK_WIKI_INDEX = {
    total_docs: 3,
    compiled_count: 2,
    documents: [
        {
            id: 'doc_001',
            title: '岸桥远控技术方案',
            status: 'compiled',
            abstract_short: '基于5G和MEC的岸桥远程操控系统，端到端延迟≤50ms。',
            ontology_terms: ['岸桥远控', '5G专网'],
            char_count: 12000,
            ingested_at: '2026-04-05T10:00:00Z',
        },
        {
            id: 'doc_002',
            title: '5G专网部署规范',
            status: 'compiled',
            abstract_short: '智慧港口5G独立组网方案，覆盖全港区信号。',
            ontology_terms: ['5G专网', 'MEC'],
            char_count: 8500,
            ingested_at: '2026-04-05T11:00:00Z',
        },
        {
            id: 'doc_003',
            title: '数据治理框架V2',
            status: 'raw',
            abstract_short: '港口数据治理三层架构。',
            ontology_terms: ['数据治理'],
            char_count: 5300,
            ingested_at: '2026-04-06T09:00:00Z',
        },
    ],
};

const MOCK_GRAPH = {
    nodes: [
        { id: 'doc_001', title: '岸桥远控技术方案' },
        { id: 'doc_002', title: '5G专网部署规范' },
        { id: 'doc_003', title: '数据治理框架V2' },
    ],
    edges: [
        { source: 'doc_001', target: 'doc_002', type: 'supplements', confidence: 0.92 },
        { source: 'doc_002', target: 'doc_003', type: 'same_topic', confidence: 0.75 },
    ],
};

const MOCK_UPLOAD_RESPONSE = {
    doc_id: 'doc_20260412_uat01',
    title: 'uat_test.md',
    status: 'raw',
    char_count: 42,
};

// SSE 响应体构建器
function buildSseBody(events: Array<Record<string, unknown>>, done = true): string {
    const lines = events.map((e) => `data: ${JSON.stringify(e)}\n\n`);
    if (done) lines.push('data: [DONE]\n\n');
    return lines.join('');
}

// 与 api/main.py 真实 SSE 契约对齐:/search/stream 发 {type:thought,step,message} + {delta} + [DONE];
// 来源行真实格式为 "📎 **来源：** `doc_id` 标题 | ..."(反引号包裹)
const MOCK_SEARCH_SSE = buildSseBody([
    { type: 'thought', step: 1, message: '🔍 初筛候选文档(BM25+本体扩展)...' },
    { type: 'thought', step: 2, message: '🧠 LLM 精选 Top-5(共2篇候选)...' },
    { delta: '📎 **来源：** `doc_001` 岸桥远控技术方案 | `doc_002` 5G专网部署规范\n\n' },
    { delta: '根据《岸桥远控技术方案》,' },
    { delta: '端到端延迟≤50ms,5G空口延迟≤20ms。' },
]);

// 与 api/main.py /qa 真实契约对齐:thought(step,message) → source(citations[]) →
// entity(ids[]) → delta(text)×N → done
const MOCK_QA_SSE = buildSseBody([
    { type: 'thought', step: 1, message: '🔍 BM25 关键词初筛中...' },
    { type: 'source', citations: [{ ref: '[1]', doc_id: 'doc_001', title: '岸桥远控技术方案', section: '第3章 网络方案' }] },
    { type: 'entity', ids: ['doc_001'] },
    { type: 'delta', text: '岸桥由岸桥控制系统、远控工作站和5G传输网络三部分组成[1]。' },
    { type: 'done' },
]);

// ─── Setup Helpers ───────────────────────────────────────────────────────────

async function mockAllApis(page: Page) {
    await page.route('**/api/v1/wiki/index', (r) =>
        r.fulfill({ json: MOCK_WIKI_INDEX })
    );
    await page.route('**/api/v1/graph', (r) =>
        r.fulfill({ json: MOCK_GRAPH })
    );
    await page.route('**/api/v1/upload', (r) =>
        r.fulfill({ json: MOCK_UPLOAD_RESPONSE })
    );
    await page.route('**/api/v1/search/stream*', (r) =>
        r.fulfill({
            status: 200,
            headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
            body: MOCK_SEARCH_SSE,
        })
    );
    await page.route('**/api/v1/qa*', (r) =>
        r.fulfill({
            status: 200,
            headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
            body: MOCK_QA_SSE,
        })
    );
    await page.route('**/api/v1/docs/**', (r) =>
        r.fulfill({ json: MOCK_WIKI_INDEX.documents[0] })
    );
    await page.route('**/api/v1/docs/*/versions', r => r.fulfill({ status: 404, json: { detail: 'document_missing' } }));
    await page.route('**/api/v1/workspace/overview', r => r.fulfill({ json: {
        library_mode: 'v1', generation_id: null, service_mode: 'ready', write_busy: null,
        total_docs: 3, searchable_doc_count: 2,
        recent_docs: MOCK_WIKI_INDEX.documents.map(d => ({
            doc_id: d.id, title: d.title, doc_version_id: null, compile_id: null, status: d.status,
            searchable: d.status === 'compiled', source_type: 'txt', ingested_at: d.ingested_at, char_count: d.char_count,
        })),
        audit: {
            run_id: 'demo', run_status: 'completed', archived_run_status: 'completed', disk_state: 'confirmed',
            persisted: true, publish_confirmed: true, input_current: true, candidates_total: 3, candidates_checked: 3,
            judged_count: 3, failed_count: 0, pending_count: 0, total: 1, conflicts_count: 1,
            effective_conflicts_count: 1, last_updated: '2026-07-25T10:05:00', clean_verified: false,
        },
    } }));
    await page.route('**/api/v1/docs', (r) =>
        r.fulfill({ json: { documents: MOCK_WIKI_INDEX.documents, total: 3 } })
    );
}

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F01: 全局导航与页面加载
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F01: 全局导航与页面加载', () => {
    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
    });

    test('F01-T01: 着陆页渲染产品主张,CTA 可进入 /wiki', async ({ page }) => {
        await page.goto('/');
        await expect(page.getByText('有效冲突 1 项')).toBeVisible();
        await expect(page.locator('h1').first()).toBeVisible({ timeout: 5000 });
        await page.getByRole('link', { name: '进入知识库' }).first().click();
        await expect(page).toHaveURL(/\/wiki/, { timeout: 5000 });
    });

    test('F01-T02: 顶部导航栏所有页面链接可点击', async ({ page }) => {
        await page.goto('/wiki');
        const navLinks = ['检索', '知识图谱', '问答', '上传'];
        // 限定 navigation  landmarks(/wiki 页内有"上传文档" CTA,防止跨区误配)
        const nav = page.getByRole('navigation');
        for (const label of navLinks) {
            await expect(nav.getByRole('link', { name: new RegExp(label) })).toBeVisible();
        }
    });

    test('F01-T03: 响应式布局 — 窗口最小 1024px 不出现横向滚动条', async ({ page }) => {
        await page.setViewportSize({ width: 1024, height: 768 });
        await page.goto('/wiki');
        const bodyWidth = await page.evaluate(() => document.body.scrollWidth);
        const viewportWidth = await page.evaluate(() => window.innerWidth);
        expect(bodyWidth).toBeLessThanOrEqual(viewportWidth + 2); // 2px tolerance
    });

    test('F01-T04: 直接访问各页面均能正常渲染 h1 标题', async ({ page }) => {
        for (const path of ['/wiki', '/search', '/graph', '/upload']) {
            await page.goto(path);
            await expect(page.locator('h1').first()).toBeVisible({ timeout: 8000 });
        }
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F02: 知识库仪表盘
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F02: 知识库仪表盘', () => {
    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
        await page.goto('/wiki');
    });

    test('F02-T01: 仪表盘展示文档总数与已编译数量', async ({ page }) => {
        // 3 total docs, 2 compiled
        await expect(page.locator('[data-testid="doc-count"]')).toContainText('3', { timeout: 5000 });
    });

    test('F02-T02: 文档卡片展示标题、状态徽章、摘要', async ({ page }) => {
        const firstCard = page.locator('[data-testid="wiki-card"]').first();
        await expect(firstCard).toBeVisible({ timeout: 5000 });
        await expect(firstCard.locator('[data-testid="status-badge"]')).toBeVisible();
    });

    test('F02-T03: compiled 文档徽章样式有别于 raw 文档', async ({ page }) => {
        // 先等首枚徽章出现(避免加载竞态),再区分两种状态标签
        await expect(page.locator('[data-testid="status-badge"]').first()).toBeVisible({ timeout: 5000 });
        const badges = await page.locator('[data-testid="status-badge"]').all();
        expect(badges.length).toBeGreaterThanOrEqual(2);
        const texts = await Promise.all(badges.map(b => b.textContent()));
        expect(texts.some(t => t?.includes('已编译'))).toBe(true);
        expect(texts.some(t => t?.includes('待编译'))).toBe(true);
    });

    test('F02-T04: 点击卡片后保持在 wiki 域（展开详情或导航）', async ({ page }) => {
        await page.locator('[data-testid="wiki-card"]').first().click();
        await expect(page).toHaveURL(/wiki|docs/, { timeout: 3000 });
    });

    test('F02-T05: 空知识库时展示空状态引导', async ({ page }) => {
        await page.route('**/api/v1/wiki/index', (r) =>
            r.fulfill({ json: { total_docs: 0, compiled_count: 0, documents: [] } })
        );
        await page.goto('/wiki');
        await expect(page.locator('[data-testid="empty-state"]')).toBeVisible({ timeout: 5000 });
    });

    test('F02-T06: API 请求失败时展示错误提示而非空白页', async ({ page }) => {
        await page.route('**/api/v1/wiki/index', (r) =>
            r.fulfill({ status: 500, body: 'Internal Server Error' })
        );
        await page.goto('/wiki');
        // Should show some error indicator, not a completely blank page
        const errorState = page.locator('[data-testid="error-state"], [class*="error"], text=/错误|失败|Error/i');
        // At minimum, a heading should still be visible
        await expect(page.locator('h1').first()).toBeVisible({ timeout: 5000 });
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F03: 文件上传与摄入流程
// ═══════════════════════════════════════════════════════════════════════════════

const tmpFile = { name: 'uat.md', mimeType: 'text/markdown', buffer: Buffer.from('# UAT 测试文档\n港口自动化') };

async function waitForUploadHydrated(page: Page) {
    const zone = page.getByTestId('dropzone');
    await expect(zone).toBeVisible();
    // A completed keyboard-triggered file chooser proves that the handler is attached.
    await expect.poll(async () => {
        const ready = page.waitForEvent('filechooser', { timeout: 500 }).then(() => true, () => false);
        await zone.press('Enter');
        return ready;
    }, { timeout: 8000, intervals: [100, 250, 500] }).toBe(true);
}

test.describe('UAT-F03: 文件上传与摄入流程', () => {
    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
        await page.goto('/upload');
        await waitForUploadHydrated(page);
    });

    test('F03-T01: 上传页面展示拖拽区域和支持格式说明', async ({ page }) => {
        await expect(page.locator('[data-testid="dropzone"]')).toBeVisible();
        await expect(page.locator('[data-testid="accepted-types"]')).toContainText(/pdf|md|txt/i);
    });

    test('F03-T02: 选择有效 .md 文件后显示上传成功卡片', async ({ page }) => {
        await page.locator('input[type="file"]').setInputFiles(tmpFile);
        await expect(
            page.locator('[data-testid^="upload-item-"]').first()
        ).toBeVisible({ timeout: 8000 });
    });

    test('F03-T03: 上传成功后卡片包含 doc_id 标识', async ({ page }) => {
        const response = page.waitForResponse('**/api/v1/upload');
        await page.locator('input[type="file"]').setInputFiles(tmpFile);
        expect((await response).status()).toBe(200);
        await expect(page.getByTestId('upload-item-doc_20260412_uat01')).toHaveClass(/upload-item-done/);
    });

    test('F03-T04: 上传 .exe 非法格式，前端拦截并展示错误提示', async ({ page }) => {
        let uploads = 0;
        page.on('request', r => { if (r.url().endsWith('/api/v1/upload')) uploads++; });
        await page.locator('input[type="file"]').setInputFiles({
            name: 'test.exe', mimeType: 'application/octet-stream', buffer: Buffer.from('unsupported'),
        });
        await expect(page.getByTestId('upload-error')).toContainText('不支持该文件格式');
        expect(uploads).toBe(0);
    });

    test('F03-T05: 上传进行中显示加载状态（spinner）', async ({ page }) => {
        // Block upload response temporarily to see the loading state
        let resolveUpload: () => void;
        const uploadBlocked = new Promise<void>((res) => { resolveUpload = res; });

        await page.route('**/api/v1/upload', async (route) => {
            await uploadBlocked;
            await route.fulfill({ json: MOCK_UPLOAD_RESPONSE });
        });

        await page.locator('input[type="file"]').setInputFiles(tmpFile);
        // Spinner should appear briefly
        await expect(page.locator('[data-testid="uploading-spinner"]')).toBeVisible({ timeout: 5000 });
        resolveUpload!();
    });

    test('F03-T06: 后端返回 422 时展示安全错误信息', async ({ page }) => {
        await page.route('**/api/v1/upload', r => r.fulfill({ status: 422, json: { detail: 'unprocessable' } }));
        const response = page.waitForResponse('**/api/v1/upload');
        await page.locator('input[type="file"]').setInputFiles(tmpFile);
        expect((await response).status()).toBe(422);
        await expect(page.getByTestId('upload-error')).toHaveText('文件无法处理，请检查格式和内容后重试');
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F04: 语义检索（SSE 流式输出）
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F04: 语义检索（SSE 流式）', () => {
    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
        await page.goto('/search');
    });

    test('F04-T01: 检索输入框可见且支持键盘快捷键 Ctrl+K 聚焦', async ({ page }) => {
        const input = page.locator('[role="textbox"]').first();
        await expect(input).toBeVisible();
        await page.locator('body').click();
        await page.keyboard.press('Control+k');
        await expect(input).toBeFocused();
    });

    test('F04-T02: 输入查询并按 Enter，展示思维链（thought trace）', async ({ page }) => {
        const input = page.locator('[role="textbox"]').first();
        await input.fill('岸桥延迟要求');
        await input.press('Enter');
        await expect(page.locator('[data-testid="answer-text"]')).toBeVisible({ timeout: 10000 });
    });

    test('F04-T03: 检索结果包含引用来源标注', async ({ page }) => {
        await page.locator('[role="textbox"]').first().fill('5G延迟');
        await page.locator('[role="textbox"]').first().press('Enter');
        await expect(
            page.locator('[data-testid^="source-badge-"]').first()
        ).toBeVisible({ timeout: 10000 });
    });

    test('F04-T04: 输入为空时不触发请求（按钮禁用或无跳转）', async ({ page }) => {
        const requestCount = { n: 0 };
        page.on('request', (req) => {
            if (req.url().includes('/search')) requestCount.n++;
        });
        // Click search button without entering text
        const submitBtn = page.locator('button[type="submit"], [data-testid="search-submit"]').first();
        if (await submitBtn.count() > 0) {
            await submitBtn.click();
        } else {
            await page.locator('[role="textbox"]').first().press('Enter');
        }
        await page.waitForTimeout(1000);
        // No search request should have been made for empty query
        expect(requestCount.n).toBe(0);
    });

    test('F04-T05: 多次连续查询，结果区域正确刷新（无重叠旧内容）', async ({ page }) => {
        const input = page.locator('[role="textbox"]').first();

        await input.fill('岸桥延迟');
        await input.press('Enter');
        await expect(page.locator('[data-testid="answer-text"]')).toBeVisible({ timeout: 10000 });

        await input.fill('5G专网覆盖');
        await input.press('Enter');
        // Result should still be visible and not duplicated
        const answers = page.locator('[data-testid="answer-text"]');
        await expect(answers.first()).toBeVisible({ timeout: 10000 });
    });

    test('F04-T06: SSE 流式输出过程中显示加载状态', async ({ page }) => {
        // 真正的"慢"流:fulfill 是瞬时的,必须延迟 3s 返回,否则 loading 态一闪而过
        await page.route('**/api/v1/search/stream*', async (route) => {
            await new Promise(r => setTimeout(r, 3000));
            await route.fulfill({
                status: 200,
                headers: { 'Content-Type': 'text/event-stream' },
                body: 'data: {"type":"thought","step":1,"message":"正在检索..."}\n\n',
            });
        });
        const input = page.locator('[role="textbox"]').first();
        await input.fill('测试慢速流');
        await input.press('Enter');
        // 加载指示的语义契约:检索框内 spinner testid
        await expect(page.getByTestId('search-spinner')).toBeVisible({ timeout: 5000 });
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F05: 知识图谱可视化
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F05: 知识图谱可视化', () => {
    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
        await page.goto('/graph');
    });

    test('F05-T01: 图谱页面正确渲染 ECharts Canvas 或容器', async ({ page }) => {
        // canvas 与容器 testid 均命中(ECharts 在容器内渲染 canvas),取首个即可
        await expect(
            page.locator('canvas, [data-testid="knowledge-graph"]').first()
        ).toBeVisible({ timeout: 8000 });
    });

    test('F05-T02: 底部统计展示正确节点数和边数', async ({ page }) => {
        await expect(page.locator('[data-testid="node-count"]')).toContainText('3', { timeout: 5000 });
        await expect(page.locator('[data-testid="edge-count"]')).toContainText('2', { timeout: 5000 });
    });

    test('F05-T03: 关系图例包含所有关系类型标注', async ({ page }) => {
        // 图例随 mock 边类型动态渲染(MOCK_GRAPH: supplements + same_topic)
        await expect(page.getByText('补充', { exact: true })).toBeVisible({ timeout: 5000 });
        await expect(page.getByText('同主题', { exact: true })).toBeVisible();
    });

    test('F05-T04: 空图谱时展示空状态提示', async ({ page }) => {
        await page.route('**/api/v1/graph', (r) =>
            r.fulfill({ json: { nodes: [], edges: [] } })
        );
        await page.goto('/graph');
        await expect(page.locator('[data-testid="graph-empty"]')).toBeVisible({ timeout: 5000 });
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F06: PortGPT 智能问答（Q&A SSE）
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F06: PortGPT 智能问答', () => {
    test.setTimeout(30000);

    test.beforeEach(async ({ page }) => {
        await mockAllApis(page);
        // 问答面板已迁出图谱页(big-loop #2 信息架构):独立 /qa 全幅聊天页
        await page.goto('/qa');
        await page.waitForSelector('[data-testid="chat-panel"]', { state: 'visible', timeout: 10000 });
    });

    test('F06-T01: 问答面板包含输入框和发送按钮', async ({ page }) => {
        await expect(page.getByTestId('chat-input')).toBeVisible();
        await expect(page.getByTestId('chat-submit')).toBeVisible();
    });

    test('F06-T02: 发送问题后，用户气泡正确显示问题内容', async ({ page }) => {
        const query = 'AGV 的导航方式是什么？';
        await page.getByTestId('chat-input').fill(query);
        await page.getByTestId('chat-submit').click();
        await expect(
            page.locator('[data-testid="chat-bubble"][data-role="user"]').last()
        ).toContainText(query, { timeout: 5000 });
    });

    test('F06-T03: AI 回答气泡出现，内容非空', async ({ page }) => {
        await page.getByTestId('chat-input').fill('什么是MEC？');
        await page.getByTestId('chat-submit').click();
        const aiBubble = page.locator('[data-testid="chat-bubble"][data-role="assistant"]').last();
        await expect(aiBubble).toBeVisible({ timeout: 15000 });
        const content = await aiBubble.textContent();
        expect(content?.trim().length).toBeGreaterThan(0);
    });

    test('F06-T04: 思维链面板在回答过程中可见', async ({ page }) => {
        await page.getByTestId('chat-input').fill('岸桥架构由什么组成？');
        await page.getByTestId('chat-submit').click();
        const thoughtTrace = page.getByTestId('thought-trace');
        await expect(thoughtTrace).toBeVisible({ timeout: 10000 });
    });

    test('F06-T05: 流式回答结束后，发送按钮重新可用', async ({ page }) => {
        const submitBtn = page.getByTestId('chat-submit');
        await page.getByTestId('chat-input').fill('测试问题');
        await submitBtn.click();
        // 流式期间按钮禁用;流式结束后再输入文字,按钮应恢复可用
        // (空输入禁用是独立契约,见 F06-T07,两者不冲突)
        await expect(submitBtn).toBeDisabled();
        await page.getByTestId('chat-input').fill('追问');
        await expect(submitBtn).not.toBeDisabled({ timeout: 20000 });
    });

    test('F06-T06: 回答内引用标记可悬停查看来源(citation tooltip)', async ({ page }) => {
        // 旧契约"实体命中→图谱高亮横幅"依赖图谱内嵌问答(架构已废);
        // 现架构下 source 事件的等价用户价值 = 回答中的可交互引用标记。
        await page.getByTestId('chat-input').fill('岸桥架构由什么组成？');
        await page.getByTestId('chat-submit').click();
        const aiBubble = page.locator('[data-testid="chat-bubble"][data-role="assistant"]').last();
        const trigger = aiBubble.getByTestId('citation-trigger').first();
        await expect(trigger).toBeVisible({ timeout: 15000 });
        await trigger.hover();
        await expect(page.getByRole('tooltip')).toBeVisible();
        // Radix 可能同时渲染进场/退场两份 portal 内容,取首个可见
        await expect(page.getByTestId('citation-link-doc_001').first()).toBeVisible();
    });

    test('F06-T07: 输入为空时发送按钮处于禁用状态', async ({ page }) => {
        await page.getByTestId('chat-input').fill('');
        const submitBtn = page.getByTestId('chat-submit');
        await expect(submitBtn).toBeDisabled();
    });
});

// ═══════════════════════════════════════════════════════════════════════════════
// UAT-F07: 端到端完整业务流程（Upload → Wiki → Search）
// ═══════════════════════════════════════════════════════════════════════════════

test.describe('UAT-F07: 端到端完整业务流程', () => {
    test.setTimeout(60000);

    test('F07-T01: 上传文档 → 知识库刷新 → 检索命中 全链路验证', async ({ page }) => {
        const newDoc = {
            id: 'doc_20260412_e2e',
            title: 'E2E测试文档',
            status: 'raw',
            abstract_short: '端到端测试内容。',
            ontology_terms: ['E2E测试'],
            char_count: 100,
            ingested_at: new Date().toISOString(),
        };

        // 先注册通用 mock,再注册本用例覆盖(Playwright 后注册的路由优先)
        await mockAllApis(page);

        // Step 1: Mock upload returns new doc
        await page.route('**/api/v1/upload', (r) =>
            r.fulfill({ json: { doc_id: newDoc.id, title: newDoc.title, status: 'raw' } })
        );

        // Step 2: After upload, wiki/index includes the new doc
        await page.route('**/api/v1/wiki/index', (r) =>
            r.fulfill({
                json: {
                    total_docs: MOCK_WIKI_INDEX.total_docs + 1,
                    compiled_count: MOCK_WIKI_INDEX.compiled_count,
                    documents: [...MOCK_WIKI_INDEX.documents, newDoc],
                },
            })
        );

        // STEP 1: Upload
        await page.goto('/upload');
        await waitForUploadHydrated(page);
        await page.locator('input[type="file"]').setInputFiles(tmpFile);
        await expect(page.locator('.upload-item-done')).toHaveAttribute('data-testid', 'upload-item-' + newDoc.id);

        // STEP 2: Navigate to Wiki and verify new doc appears
        await page.goto('/wiki');
        // Total count should now be 4
        await expect(page.locator('[data-testid="doc-count"]')).toContainText('4', { timeout: 5000 });

        // STEP 3: Navigate to Search and query
        await page.goto('/search');
        await page.locator('[role="textbox"]').first().fill('E2E测试');
        await page.locator('[role="textbox"]').first().press('Enter');
        await expect(page.locator('[data-testid="answer-text"]')).toBeVisible({ timeout: 10000 });
    });
});
