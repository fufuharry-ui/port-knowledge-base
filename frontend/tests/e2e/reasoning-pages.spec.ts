/**
 * tests/e2e/reasoning-pages.spec.ts — 推理能力页面可见性 e2e 守卫 (Big-Loop #4)
 *
 * 用 Playwright route 拦截 mock 后端响应,无需真实 API Key。
 * 守卫三个新页面(/ontology、/entity-graph、/consistency)的核心可见内容——
 * 防止未来 api.ts 形状变化悄悄断页(评审发现 #1 的回归网)。
 */
import { test, expect, type Page, type TestInfo, type APIRequestContext } from '@playwright/test';
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { appendFile, mkdtemp, readFile, realpath, rename, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';

const API = 'http://localhost:8000';
test.use({ proxy: { server: 'http://127.0.0.1:9', bypass: 'localhost,127.0.0.1' } });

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


// P6-C. All HTTP calls below go to the real application. Only the model and
// specified storage faults are controlled by the isolated child process.
async function isolatedAudit(info: TestInfo, ids: string, request: APIRequestContext) {
    const repo = resolve('..');
    const localPython = join(repo, '.cache/rf05-venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
    const python = process.env.RF05_PYTHON ?? (existsSync(localPython) ? localPython : 'python');
    const parent = await realpath(tmpdir());
    const root = await mkdtemp(join(parent, 'rf05-p6-'));
    const log = info.outputPath('transcript.jsonl');
    const record = (entry: object) => appendFile(log, JSON.stringify({ time: new Date().toISOString(), ...entry }) + '\n');
    const scenario = async (params: object) => {
        await writeFile(join(root, 'scenario.json'), JSON.stringify({ ids, ...params }));
        await record({ scenario: params });
    };
    let stop = async () => {};
    async function start() {
        const child = spawn(python, ['-I', '-B', '-X', 'utf8', join(repo, 'tests/conftest.py')], {
            cwd: root, windowsHide: true, stdio: 'pipe',
        });
        let errors = '';
        child.stderr.on('data', chunk => { errors += chunk.toString(); });
        const exited = new Promise<number | null>(done => child.once('close', done));
        stop = async () => {
            child.stdin.end();
            const timer = setTimeout(() => child.kill(), 6000);
            const code = await exited;
            clearTimeout(timer);
            await record({ stopped: child.pid, code, errors });
            expect(code, errors).toBe(0);
        };
        await new Promise<void>((done, reject) => {
            const timer = setTimeout(() => reject(new Error('FastAPI startup timeout ' + errors)), 20000);
            child.once('error', reject);
            child.stdout.on('data', chunk => {
                if (chunk.toString().includes('P6_READY')) { clearTimeout(timer); done(); }
            });
            child.once('close', () => { clearTimeout(timer); reject(new Error(errors)); });
        });
        await record({ started: child.pid, root, ids });
    }
    async function send(method: 'GET' | 'POST', endpoint = 'consistency', data?: object) {
        const res = await request.fetch('http://127.0.0.1:8000/api/v1/' + endpoint, { method, data });
        const raw = await res.text();
        await record({ method, endpoint, data, status: res.status(), raw });
        expect(res.status(), raw).toBe(200);
        return raw;
    }
    async function audit(method: 'GET' | 'POST' = 'GET') {
        return JSON.parse(await send(method));
    }
    async function pageCall(page: Page, method: string, action: () => Promise<unknown>) {
        const [response] = await Promise.all([
            page.waitForResponse(r => r.url() === API + '/api/v1/consistency' &&
                r.request().method() === method && r.status() === 200), action(),
        ]);
        const result = await response.json();
        await record({ browser: page.url(), method, data: response.request().postDataJSON(), result });
        return result;
    }
    async function finish() {
        try {
            await stop();
            const calls = join(root, 'calls.jsonl');
            if (existsSync(calls)) await record({ modelBatches: await readFile(calls, 'utf8') });
        } finally {
            const target = await realpath(root);
            if (dirname(target) !== parent || !basename(target).startsWith('rf05-p6-')) throw Error('Unexpected fixture path');
            await rm(target, { recursive: true, force: true });
            await record({ removed: target, exists: existsSync(target) });
        }
    }
    try {
        await scenario({});
        await start();
    } catch (err) {
        await finish();
        throw err;
    }
    return { root, audit, scenario, send, pageCall, finish, restart: async () => { await stop(); await start(); } };
}

async function forbidClean(page: Page) {
    await expect(page.locator('[data-role="consistency-clean"], .text-success')).toHaveCount(0);
    await expect(page.getByText(/知识库内一致/)).toHaveCount(0);
}

test.describe('RF05 P6 real FastAPI', () => {
    test.describe.configure({ mode: 'serial', timeout: 90000 });

    for (const fatal of [401, 402]) {
        test('C1 nav history manual recovery reload ' + fatal, async ({ page, request }, info) => {
            const app = await isolatedAudit(info, 'ABCDEFG', request);
            try {
                await app.scenario({ hits: 'B' });
                const first = await app.audit('POST');
                expect(first.run_status).toBe('completed');
                await page.goto('/ontology');
                const nav = page.locator('header nav a[href="/consistency"]');
                await expect(nav).toHaveAttribute('title', '稽核');
                await app.pageCall(page, 'GET', () => nav.click());
                await expect(page).toHaveURL(/\/consistency$/);
                await app.scenario({ omit: 'DEF', fatal });
                const partial = await app.pageCall(page, 'POST', () => page.getByRole('button', { name: '触发稽核' }).click());
                expect(partial).toMatchObject({ run_status: 'partial', judged_count: 2, failed_count: 4,
                    last_complete_report: { run_id: first.run_id, total: 1 } });
                await expect(page.getByText(/已判定 2\/6 对，失败 4 对/)).toBeVisible();
                await expect(page.getByText(fatal === 401 ? /模型服务认证失败/ : /模型服务额度不足/)).toBeVisible();
                await forbidClean(page);
                const history = page.getByRole('heading', { name: '历史完整报告' });
                await history.scrollIntoViewIfNeeded();
                await expect(page.getByText(new RegExp(first.run_id))).toBeVisible();
                await expect(page.getByText(/CONFLICT_AB/)).toBeVisible();
                await app.scenario({});
                const retry = page.getByRole('button', { name: '仅重试失败项' });
                await retry.scrollIntoViewIfNeeded();
                await expect(retry).toBeEnabled();
                const merged = await app.pageCall(page, 'POST', () => retry.click());
                expect(merged).toMatchObject({ run_status: 'completed', judged_count: 6, total: 0 });
                expect(merged.pair_results.slice(0, 2)).toEqual(partial.pair_results.slice(0, 2));
                const calls = (await readFile(join(app.root, 'calls.jsonl'), 'utf8')).trim().split('\n');
                expect(calls).toHaveLength(5);
                expect(JSON.parse(calls[4])).toEqual(['D', 'E', 'F', 'G'].map(b => ['doc_A', 'doc_' + b]));
                await expect(page.getByText(/知识库内一致/)).toBeVisible();
                const reload = await app.pageCall(page, 'GET', () => page.reload());
                expect(reload.run_id).toBe(merged.run_id);
                await expect(page.getByText(/已比对 6 对候选文档/)).toBeVisible();
                await expect(page.getByText(/知识库内一致/)).toBeVisible();
            } finally { await app.finish(); }
        });
    }

    test('C3 seven stages on the same evidence in search streams and wiki', async ({ page, request }, info) => {
        const app = await isolatedAudit(info, 'ABC', request);
        try {
            const observe = async (step: number, expected: string[]) => {
                const report = await app.audit();
                expect(report.effective_contradictions.map((v: { doc_b: string }) => v.doc_b))
                    .toEqual(expected.map(b => 'doc_' + b));
                const query = 'latency ' + step;
                const basic = JSON.parse(await app.send('POST', 'search', { query })).answer;
                const stream = await app.send('GET', 'search/stream?q=' + encodeURIComponent(query));
                const qa = await app.send('POST', 'qa', { query });
                expect(stream).toContain('data: [DONE]');
                expect(qa).toMatch(/"type":\s*"done"/);
                const events = (raw: string) => raw.split(/\r?\n/).filter(l => l.startsWith('data: ') && !l.includes('[DONE]'))
                    .map(l => JSON.parse(l.slice(6))).map(event => event.delta ?? event.text ?? '').join('');
                const wiki = await app.pageCall(page, 'GET', () => page.goto('/wiki/doc_A'));
                expect(wiki.run_id).toBe(report.run_id);
                await expect(page.getByRole('heading', { name: '资料A' })).toBeVisible();
                for (const b of ['B', 'C']) {
                    const label = 'CONFLICT_A' + b;
                    for (const answer of [basic, events(stream), events(qa)]) {
                        expect(answer).toContain('LOCAL_ANSWER');
                        expect(answer.includes(label), 'step ' + step + ' ' + label).toBe(expected.includes(b));
                    }
                    await expect(page.getByText(new RegExp(label))).toHaveCount(expected.includes(b) ? 1 : 0);
                }
                return report;
            };
            await app.scenario({ hits: 'BC' });
            const initial = await app.audit('POST');
            expect(initial.run_status).toBe('completed');
            await observe(1, ['B', 'C']);
            await app.scenario({ hits: 'C', omit: 'B' });
            expect((await app.audit('POST')).run_status).toBe('partial');
            await observe(2, ['B', 'C']);
            await app.scenario({ deny: true });
            const suspended = await app.audit('POST');
            expect(suspended).toMatchObject({ run_status: 'partial', input_current: null,
                effective_contradictions: [], failed_pairs: [{ doc_b: 'doc_B', outcome: 'missing_evidence' }] });
            expect(suspended.pair_results[1].outcome).toBe('no_conflict');
            await observe(3, []);
            await app.scenario({});
            const restored = await observe(4, ['B']);
            expect(restored.last_complete_report.input_current).toBe(true);
            expect(restored.effective_contradictions[0].verified_run_id).toBe(initial.run_id);
            await app.scenario({ outage: true });
            expect((await app.audit('POST')).run_status).toBe('failed');
            await observe(5, ['B']);
            await appendFile(join(app.root, 'raw/doc_B.txt'), 'changed beyond 2000');
            expect((await observe(6, [])).input_current).toBe(false);
            // Retire this isolated fixture's snapshots and present the original text with a legacy report.
            await writeFile(join(app.root, 'raw/doc_B.txt'), 'doc_B'.repeat(500));
            await rename(join(app.root, '.runtime/consistency-snapshots'), join(app.root, 'retired-snapshots'));
            await writeFile(join(app.root, 'meta/consistency/contradictions.yaml'),
                JSON.stringify({ total: 2, contradictions: initial.contradictions }));
            expect((await observe(7, [])).run_status).toBe('legacy_unverified');
        } finally { await app.finish(); }
    });

    for (const fault of ['after_state', 'verify']) {
        for (const stage of ['R3-zero', 'R3-hits', 'R1-first']) {
            test('C2 ' + fault + ' ' + stage + ' restart reload', async ({ page, request }, info) => {
                const app = await isolatedAudit(info, 'ABC', request);
                try {
                    const first = stage === 'R1-first';
                    let complete, partial;
                    if (!first) {
                        await app.scenario({ hits: 'BC' });
                        complete = await app.audit('POST');
                        await app.scenario({ omit: 'C' });
                        partial = await app.audit('POST');
                        expect(partial.run_status).toBe('partial');
                    }
                    await app.scenario({ hits: stage === 'R3-hits' ? 'BC' : '', fault });
                    const failed = await app.audit('POST');
                    expect(failed).toMatchObject({ run_status: 'completed', persisted: false,
                        total: stage === 'R3-hits' ? 2 : 0, publish_confirmed: false,
                        disk_state: 'replaced_unverified', effective_contradictions: [] });
                    const immediate = await app.audit();
                    await app.restart();
                    const restarted = await app.audit();
                    const browser = await app.pageCall(page, 'GET', () => page.goto('/consistency'));
                    for (const action of ['open', 'reload']) {
                        if (action === 'reload') {
                            const refreshed = await app.pageCall(page, 'GET', () => page.reload());
                            expect(refreshed).toEqual(restarted);
                        }
                        await expect(page.getByText(/最新写入未确认/)).toBeVisible();
                        await forbidClean(page);
                        if (!first) {
                            await expect(page.getByText(/以下为上次已确认的历史报告/)).toBeVisible();
                            await expect(page.getByText(new RegExp(complete.run_id))).toBeVisible();
                            await expect(page.getByText(/CONFLICT_AC/)).toBeVisible();
                        } else {
                            await expect(page.getByText(/暂无已确认报告/)).toBeVisible();
                            await expect(page.getByText(/历史完整报告/)).toHaveCount(0);
                        }
                    }
                    for (const result of [immediate, restarted, browser]) {
                        expect(result.run_id).not.toBe(failed.run_id);
                        expect(result.disk_state).toBe('replaced_unverified');
                        if (first) {
                            expect(result.publish_confirmed).toBe(false);
                            expect(result.effective_contradictions).toEqual([]);
                            expect(result.last_complete_report).toBeFalsy();
                        } else {
                            expect(result.run_id).toBe(partial.run_id);
                            expect(result.last_complete_report.run_id).toBe(complete.run_id);
                            expect(result.effective_contradictions).toMatchObject([{ doc_b: 'doc_C' }]);
                        }
                    }
                } finally { await app.finish(); }
            });
        }
    }
});
