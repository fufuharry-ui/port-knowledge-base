/**
 * tests/e2e/reasoning-pages.spec.ts — 推理能力页面可见性 e2e 守卫 (Big-Loop #4)
 *
 * 用 Playwright route 拦截 mock 后端响应,无需真实 API Key。
 * 守卫三个新页面(/ontology、/entity-graph、/consistency)的核心可见内容——
 * 防止未来 api.ts 形状变化悄悄断页(评审发现 #1 的回归网)。
 */
import { test, expect } from '@playwright/test';

const API = 'http://localhost:8000';

test.beforeEach(async ({ page }) => {
    await page.route(/^https:\/\/fonts\.(googleapis|gstatic)\.com\//, r => r.abort());
});

const complete = {
    status: 'success', schema_version: 2, run_id: 'R1', run_status: 'completed',
    persisted: true, publish_confirmed: true, input_current: true,
    total: 0, conflicts_count: 0, conflict_count: 0, no_conflict_count: 15,
    candidates_total: 15, judged_count: 15, candidates_checked: 15,
    failed_count: 0, pending_count: 0, failed_pairs: [], effective_contradictions: [],
    last_updated: '2026-06-29T22:43:00+08:00', contradictions: [],
    pair_results: Array.from({ length: 15 }, (_, i) => ({
        doc_a: 'doc_A', doc_b: 'doc_' + String.fromCharCode(66 + i), outcome: 'no_conflict', retryable: false,
    })),
};
const conflict = {
    doc_a: 'doc_A', doc_b: 'doc_B', conflict_point: '端到端延迟要求',
    reasoning_chain: 'A说≤10ms,B说≤20ms', confidence: 0.85,
};
const positive = {
    ...complete, conflict_count: 1, no_conflict_count: 14, total: 1, conflicts_count: 1,
    contradictions: [conflict], effective_contradictions: [conflict],
    pair_results: [{ ...conflict, outcome: 'conflict', retryable: false }, ...complete.pair_results.slice(1)],
};
const failures = complete.pair_results.slice(11).map(p => ({ ...p, outcome: 'timeout', retryable: true }));
const partial = {
    ...complete, run_status: 'partial', run_id: 'R2', judged_count: 11,
    candidates_checked: 11, no_conflict_count: 11, failed_count: 4, failed_pairs: failures,
    pair_results: [...complete.pair_results.slice(0, 11), ...failures],
    last_complete_report: { ...positive, available: true },
};

test.describe('Big-Loop #4 推理页面可见性', () => {

    test('F-1: /ontology 渲染本体树 + 节点数', async ({ page }) => {
        await page.route(`${API}/api/v1/ontology`, route =>
            route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    ontology_tree: [
                        { term: '智慧港口', parent: null, definition: '根概念', children: [
                            { term: '港口自动化', parent: '智慧港口', definition: '自动化', children: [] },
                        ]},
                    ],
                    total_nodes: 42,
                    last_updated: '2026-06-29T21:49:00+08:00',
                }),
            })
        );

        await page.goto('/ontology');
        await expect(page.getByRole('heading', { name: '本体知识树' })).toBeVisible();
        await expect(page.getByText('智慧港口', { exact: true })).toBeVisible();
        await expect(page.getByText('根概念')).toBeVisible();
        await expect(page.getByText('42', { exact: true })).toBeVisible();
    });

    test('F-2: /entity-graph 查询后显示邻居 + 关系边', async ({ page }) => {
        await page.route(`${API}/api/v1/entity-graph*`, route =>
            route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    term: '5G技术', depth: 2,
                    neighbors: ['eMBB', 'uRLLC'],
                    edges: [
                        { source: 'eMBB', target: '5G技术', type: 'part_of', confidence: 0.9, doc_id: 'doc_001' },
                    ],
                    total_edges: 10,
                }),
            })
        );

        await page.goto('/entity-graph');
        await page.getByRole('button', { name: '探索' }).click();
        await expect(page.getByText('eMBB').first()).toBeVisible();
        await expect(page.getByText('相关关系边')).toBeVisible();
        await expect(page.getByRole('cell', { name: 'eMBB' })).toBeVisible();
    });

    test('F-3: /consistency 矛盾为 0 时诚实展示一致', async ({ page }) => {
        await page.route(`${API}/api/v1/consistency*`, route =>
            route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify(complete),
            })
        );

        await page.goto('/consistency');
        await expect(page.getByRole('heading', { name: '一致性稽核' })).toBeVisible();
        await expect(page.getByText('知识库内一致,未检出矛盾')).toBeVisible();
        await expect(page.getByRole('region', { name: '稽核统计' }).getByText('15', { exact: true })).toBeVisible();
        await expect(page.getByRole('button', { name: /触发稽核/ })).toBeVisible();
    });

    test('F-3b: /consistency 有矛盾时展示冲突列表', async ({ page }) => {
        await page.route(`${API}/api/v1/consistency*`, route =>
            route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify(positive),
            })
        );

        await page.goto('/consistency');
        await expect(page.getByText('检出 1 处跨文档矛盾')).toBeVisible();
        await expect(page.getByText('端到端延迟要求')).toBeVisible();
        await expect(page.getByText(/10ms.*20ms|A说.*B说/)).toBeVisible();
    });

    test('F-6: NavBar 含三个新入口', async ({ page }) => {
        await page.route(`${API}/api/v1/ontology`, route =>
            route.fulfill({
                status: 200, contentType: 'application/json',
                body: JSON.stringify({ ontology_tree: [], total_nodes: 0 }),
            })
        );
        await page.goto('/ontology');
        // 等 NavBar 渲染就绪
        await expect(page.locator('header nav')).toBeVisible();
        await expect(page.locator('header nav a[href="/ontology"]')).toBeVisible();
        await expect(page.locator('header nav a[href="/entity-graph"]')).toBeVisible();
        await expect(page.locator('header nav a[href="/consistency"]')).toBeVisible();
    });
});

test.describe('Big-Loop #7 文档枢纽 + 连贯穿梭', () => {
    // 串行:动态路由 /wiki/[id] 在 dev server 首次编译较慢,
    // 并行三实例会压垮冷编译;串行让首测预热,后续复用编译缓存。
    test.describe.configure({ mode: 'serial' });

    const mockDoc = {
        id: 'doc_20260405_001', title: '岸桥远控方案', status: 'compiled',
        abstract_short: '岸桥远控的网络延迟要求与架构。',
        ontology_terms: ['岸桥远控', '5G专网'], char_count: 12000,
    };
    const mockGraph = {
        nodes: [{ id: 'doc_20260405_001', title: '岸桥远控方案' },
                { id: 'doc_20260405_003', title: '5G白皮书' }],
        edges: [{ source: 'doc_20260405_001', target: 'doc_20260405_003', type: 'same_topic', confidence: 0.9 }],
    };

    test('G-1: /wiki/[id] 文档枢纽展示摘要+实体+关联(修复旧404)', async ({ page }) => {
        await page.route(`${API}/api/v1/docs/doc_20260405_001`, route =>
            route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(mockDoc) }));
        await page.route(`${API}/api/v1/graph`, route =>
            route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(mockGraph) }));
        await page.route(`${API}/api/v1/consistency`, route =>
            route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ contradictions: [], total: 0 }) }));

        await page.goto('/wiki/doc_20260405_001');
        // 标题 + 摘要
        await expect(page.getByRole('heading', { name: '岸桥远控方案' })).toBeVisible();
        await expect(page.getByText(/网络延迟要求与架构/)).toBeVisible();
        // 实体 chip 可点 → 实体图谱页预填
        await expect(page.locator(`a[href*="/entity-graph?term="]`)).toHaveCount(2);
        // 关联文档可点 → 另一文档枢纽
        await expect(page.locator('a[href="/wiki/doc_20260405_003"]')).toBeVisible();
        // 不应有 404
        await expect(page.getByText('404')).toHaveCount(0);
    });

    test('G-2: 实体 chip 链接含预填 term(depth=2)', async ({ page }) => {
        await page.route(`${API}/api/v1/docs/doc_20260405_001`, route =>
            route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(mockDoc) }));
        await page.route(`${API}/api/v1/graph`, route =>
            route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(mockGraph) }));
        await page.route(`${API}/api/v1/consistency`, route =>
            route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ contradictions: [], total: 0 }) }));
        await page.goto('/wiki/doc_20260405_001');
        const chip = page.locator(`a[href*="/entity-graph?term="]`).first();
        const href = await chip.getAttribute('href');
        expect(href).toContain('term=');
        expect(href).toContain('depth=2');
    });

    test('G-3: 不存在的文档 ID → 优雅 notFound 态(非裸 404)', async ({ page }) => {
        await page.route(`${API}/api/v1/docs/doc_missing`, route =>
            route.fulfill({ status: 404 }));
        await page.route(`${API}/api/v1/graph`, route =>
            route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ nodes: [], edges: [] }) }));
        await page.route(`${API}/api/v1/consistency`, route =>
            route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ contradictions: [], total: 0 }) }));
        await page.goto('/wiki/doc_missing');
        await expect(page.getByText(/文档不存在/)).toBeVisible();
        // 返回链接(notFound 分支文案"返回知识库")
        await expect(page.getByRole('link', { name: /返回知识库/ })).toBeVisible();
    });
});


test.describe('RF-05 运营可信', () => {
    for (const [status, label] of [
        ['not_run', '尚未稽核'], ['legacy_unverified', '旧版报告'], ['no_candidates', '无可比材料'],
        ['corrupt_report', '报告损坏'], ['failed', '稽核失败'],
    ]) {
        test(`/consistency ${status} 禁绿`, async ({ page }) => {
            const failed = status === 'failed';
            const rejected = complete.pair_results.map(p => ({ ...p, outcome: 'parse_error', retryable: true }));
            await page.route('**/api/v1/consistency', r => r.fulfill({ json: {
                ...complete, run_status: status, candidates_checked: 0, judged_count: 0, no_conflict_count: 0,
                candidates_total: failed ? 15 : 0, failed_count: failed ? 15 : 0,
                failed_pairs: failed ? rejected : [], pair_results: failed ? rejected : [],
                persisted: failed || status === 'no_candidates', publish_confirmed: failed || status === 'no_candidates',
            }}));
            await page.goto('/consistency');
            await expect(page.getByText(label)).toBeVisible();
            await expect(page.locator('[data-role="consistency-clean"], .text-success')).toHaveCount(0);
            if (failed) await expect(page.getByRole('button', { name: '仅重试失败项' })).toBeVisible();
        });
    }

    test('/consistency stale → partial → retry exactly four → completed', async ({ page }) => {
        const calls: unknown[] = [];
        await page.route('**/api/v1/consistency', route => {
            const request = route.request();
            calls.push([request.method(), request.postDataJSON()]);
            const json = calls.length === 1 ? { ...complete, input_current: false }
                : calls.length === 2 ? partial : { ...complete, run_id: 'R3' };
            return route.fulfill({ json });
        });
        await page.goto('/consistency');
        await expect(page.getByText('知识库已更新，当前报告为历史结果，请重新稽核')).toBeVisible();
        await expect(page.locator('[data-role="consistency-clean"], .text-success')).toHaveCount(0);
        await page.getByRole('button', { name: '触发稽核' }).click();
        await expect(page.getByText(/11\s*\/\s*15/)).toBeVisible();
        await expect(page.getByText('端到端延迟要求')).toBeVisible();
        await expect(page.getByText(/历史完整报告/)).toBeVisible();
        await expect(page.getByText(/doc_P/)).toBeVisible();
        await expect(page.locator('[data-role="consistency-clean"], .text-success')).toHaveCount(0);
        await page.getByRole('button', { name: '仅重试失败项' }).click();
        await expect(page.getByText(/知识库内一致/)).toBeVisible();
        expect(calls).toEqual([['GET', null], ['POST', null],
            ['POST', { retry_failed_only: true, base_run_id: 'R2' }]]);
    });

    test('/consistency failed publication retains historical conflict', async ({ page }) => {
        await page.route('**/api/v1/consistency', route => route.fulfill({ json:
            route.request().method() === 'GET' ? positive :
                { ...complete, persisted: false, publish_confirmed: false, disk_state: 'replaced_unverified' },
        }));
        await page.goto('/consistency');
        await expect(page.getByText('端到端延迟要求')).toBeVisible();
        await page.getByRole('button', { name: '触发稽核' }).click();
        await expect(page.getByRole('alert').filter({ hasText: '历史' })).toBeVisible();
        await expect(page.getByText('端到端延迟要求')).toBeVisible();
        await expect(page.locator('[data-role="consistency-clean"], .text-success')).toHaveCount(0);
    });

    test('wiki displays effective conflict only, clears it on navigation and failed GET', async ({ page }) => {
        await page.route('**/api/v1/docs/*', r => r.fulfill({ json: {
            id: r.request().url().split('/').pop(), title: '资料' + r.request().url().slice(-1),
        }}));
        await page.route('**/api/v1/graph', r => r.fulfill({ json: { nodes: [], edges: [
            { source: 'doc_A', target: 'doc_C', type: 'same_topic' },
        ]}}));
        let requests = 0;
        await page.route('**/api/v1/consistency', r => ++requests === 1
            ? r.fulfill({ json: { ...partial, effective_contradictions: [conflict] } })
            : r.fulfill({ status: 503 }));
        await page.goto('/wiki/doc_A');
        await expect(page.getByText(/端到端延迟要求/)).toBeVisible();
        await page.locator('a[href="/wiki/doc_C"]').click();
        await expect(page.getByRole('heading', { name: '资料C' })).toBeVisible();
        await expect(page.getByText(/端到端延迟要求/)).toHaveCount(0);
    });
});
