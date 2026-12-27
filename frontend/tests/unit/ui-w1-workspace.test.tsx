import '@testing-library/jest-dom';
import { StrictMode } from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { TextDecoder, TextEncoder } from 'util';
import HomePage from '@/app/page';
import NavBar from '@/components/NavBar';
import DocHub from '@/components/DocHub';
import OntologyTree from '@/components/OntologyTree';
import WorkspaceClient from '@/components/workspace/WorkspaceClient';
import ComponentCatalog, { trustLabels } from '@/components/workspace/ComponentCatalog';
import { createWorkspaceTurn, streamWorkspaceTurn, validAudit, type WorkspaceComponent } from '@/lib/workspace-stream';
import type { WorkspaceTurnRequest } from '@/lib/api';

let mockParams = '';
jest.mock('next/navigation', () => ({
    usePathname: () => '/workspace',
    useSearchParams: () => new URLSearchParams(mockParams),
}));
// Exercise the installed ESM renderer here instead of Jest's text-only Markdown stub.
jest.mock('react-markdown', () => process.getBuiltinModule('node:module').createRequire(__filename)('react-markdown'));

const originalFetch = global.fetch;
const originalDecoder = global.TextDecoder;
const originalScroll = HTMLElement.prototype.scrollIntoView;
const fetchMock = jest.fn();
beforeEach(() => {
    mockParams = '';
    fetchMock.mockReset();
    Object.assign(global, { fetch: fetchMock, TextDecoder });
    HTMLElement.prototype.scrollIntoView = jest.fn();
});
afterEach(() => {
    jest.useRealTimers();
    Object.assign(global, { fetch: originalFetch, TextDecoder: originalDecoder });
    HTMLElement.prototype.scrollIntoView = originalScroll;
});

const meta = { type: 'meta', protocol: 'workspace_stream_v1', turn_id: '1', library_mode: 'v2_active', generation_id: 'G1' };
const done = { type: 'done', completed: true };
const doc = (doc_id: string) => ({
    doc_id, title: '文档' + doc_id, doc_version_id: 'V1', compile_id: 'C1', char_count: 100,
    ingested_at: '2026-12-26T10:30', source_type: 'txt', status: 'compiled', searchable: true,
});
const route = (level: string, ids: string[] = [], doc_id: string | null = null) => ({
    type: 'route', level, notices: [] as Array<{ code: string; doc_id: string }>, single_doc_focus: false,
    resolved_context: { doc_id, term: null, has_explicit_compare: ids.length > 0, explicit_compare_valid_ids: ids },
});
const source = (ids: string[], evidence_status = 'supported') => ({ type: 'source', evidence_status, sources: ids.map(doc) });
const delta = { type: 'delta', text: '回答', trust: 'llm_analysis' };
const direct = source([], 'direct_tool');
const matrix = (ids: string[]) => ({
    type: 'component', component: 'doc_comparison_matrix', trust: 'snapshot_derived',
    data: {
        docs: ids.map(id => ({ ...doc(id), analysis_inclusion: 'included' })),
        included_refs: ids.map(doc), analysis_mode: 'full_comparison',
    },
});
const ab = ['A', 'B'];
const req = { query: '比较', context: { compare_doc_ids: ab, compare_versions: { A: 'V1' }, compare_compile_ids: { B: 'C1' } } };
const auto = { query: '问答' };
const l2 = route('L2', ab);
const l1 = route('L1');
const l0 = route('L0');
const ok = [meta, l2, delta, matrix(ab), source(ab), done];
const clean = {
    run_id: 'test', run_status: 'completed', archived_run_status: 'completed', persisted: true,
    publish_confirmed: true, input_current: true, disk_state: 'confirmed', candidates_total: 2,
    candidates_checked: 2, judged_count: 2, failed_count: 0, pending_count: 0, total: 0, conflicts_count: 0,
    effective_conflicts_count: 0, last_updated: null, clean_verified: true,
};
const audit = {
    type: 'component', component: 'audit_status_card', trust: 'audit_store_projection',
    data: { summary: clean, contradictions: [], effective_contradictions: [] },
};

function parse(frames: unknown[], request: WorkspaceTurnRequest = auto) {
    const turn = createWorkspaceTurn(request);
    frames.forEach(turn.push);
    return turn.finish();
}

function response(frames: unknown[]) {
    const bytes = new TextEncoder().encode(': ping\r\n\r\n' + frames.map(x => 'data: ' + JSON.stringify(x)).join('\r\n\r\n'));
    const split = bytes.indexOf(0xe5) + 1;
    const read = jest.fn().mockResolvedValueOnce({ done: false, value: bytes.slice(0, split) })
        .mockResolvedValueOnce({ done: false, value: bytes.slice(split) }).mockResolvedValue({ done: true });
    return { ok: true, body: { getReader: () => ({ read, cancel: async () => {}, releaseLock: jest.fn() }) } };
}

test('original A/B stays bound through caller mutation and an internally consistent C/D response', () => {
    const mutable = { query: '比较', context: { compare_doc_ids: [...ab], compare_versions: { A: 'V1' } } };
    const turn = createWorkspaceTurn(mutable);
    const cd = ['C', 'D'];
    mutable.context.compare_doc_ids = cd;
    [meta, route('L2', cd), matrix(cd), source(cd), done].forEach(turn.push);
    expect(turn.finish()).toBeNull();
    expect(parse(ok, req)?.source.sources).toHaveLength(2);
    expect(parse([meta, route('L1', ['A']), source(['C']), done], req)).toBeNull();
    expect(parse([meta, route('L1', ['A']), source(['A']), done], req)).not.toBeNull();
    for (const bad of [['B', 'A'], ['A', 'A'], ['A', 'C']]) {
        expect(parse([meta, route('L2', bad), matrix(bad), source(bad), done], req)).toBeNull();
    }
    expect(parse([meta, route('L2'), matrix(ab), source(ab), done], req)).toBeNull();
});

test.each(['qa', 'auto', 'compare'] as const)('single comparison selection and L1 sources in %s mode', mode => {
    const request = { query: '查证', context: { mode_hint: mode, compare_doc_ids: ['doc_a'] } };
    const selected = route('L1', ['doc_a']);
    const result = (id: string) => parse([meta, selected, delta, source([id]), done], request);
    expect(result('doc_a')).not.toBeNull();
    if (mode === 'qa') expect(result('doc_b')?.source.sources).toEqual([doc('doc_b')]);
    else expect(result('doc_b')).toBeNull();
    expect(parse([meta, route('L1', ['doc_b']), delta, source(['doc_b']), done], request)).toBeNull();
});

test.each(['supported', 'insufficient_evidence'])('single focus only accepts the selected source for %s', status => {
    const request = { query: '分析正文', context: { doc_id: 'A' } };
    const focused = { ...route('L1', [], 'A'), single_doc_focus: true };
    const result = (ids: string[]) => parse([meta, focused, delta, source(ids, status), done], request);
    expect(result(['A'])?.source.sources).toEqual([doc('A')]);
    expect(result(['B'])).toBeNull();
    expect(result(['A', 'B'])).toBeNull();
});

test('version and compile notices are bound to the exact participating document', () => {
    const changed = matrix(ab);
    const evidence = source(ab);
    for (const group of [changed.data.docs, changed.data.included_refs, evidence.sources]) {
        group[0].doc_version_id = 'V2';
        group[1].compile_id = 'C2';
    }
    const r = route('L2', ab);
    const input = [meta, r, changed, evidence, done];
    expect(parse(input, req)).toBeNull();
    r.notices.push({ code: 'version_changed', doc_id: 'A' }, { code: 'compile_changed', doc_id: 'A' });
    expect(parse(input, req)).toBeNull();
    r.notices.push({ code: 'compile_changed', doc_id: 'B' });
    expect(parse(input, req)).not.toBeNull();
    const focus = { query: 'q', context: { doc_id: 'A', doc_version_id: 'V2' } };
    expect(parse([meta, route('L1', [], 'A'), source(['A']), done], focus)).toBeNull();
});

test.each(['supported', 'insufficient_evidence'])('L2 always needs one matrix with identical ordered refs for %s', status => {
    for (const [r, request] of [[route('L2'), auto], [l2, req]] as const) {
        const m = matrix(ab);
        const mismatched = source(ab, status);
        mismatched.sources[1].compile_id = 'C2';
        for (const bad of [
            [source(ab, status)], [m, m, source(ab, status)], [m, source(['B', 'A'], status)],
            [m, source(['A', 'A'], status)], [m, mismatched], [m, source(['A'], status)],
            [{ ...m, data: { ...m.data, included_refs: [doc('A')] } }, source(['A'], status)],
            [{ ...m, data: { ...m.data, analysis_mode: 'metadata_only_single_evidence' } }, source(ab, status)],
        ]) expect(parse([meta, r, ...bad, done], request)).toBeNull();
        m.data.docs[1].analysis_inclusion = 'excluded';
        m.data.included_refs.pop();
        m.data.analysis_mode = 'metadata_only_single_evidence';
        expect(parse([meta, r, m, source(['A'], status), done], request)).not.toBeNull();
    }
});

test('sticky invalidity, ordering, metadata, evidence and terminal frames', () => {
    const s = source(['A']);
    for (const bad of [
        [l1, s, done], [meta, meta, l1, s, done], [meta, l1, l1, s, done], [meta, l1, s, s, done],
        [meta, l1, s, delta, done], [meta, l1, s], [meta, l1, s, { ...done, completed: false }],
        [meta, l1, s, done, done], [meta, l1, { type: 'error' }, s, done], [meta, l1, done],
        [meta, l0, s, done], [meta, l1, direct, done], [meta, l1, source([]), done],
        [meta, l1, source([], 'insufficient_evidence'), done], [meta, l1, source(['A'], 'no_candidates'), done],
        [meta, l1, source(['A'], 'empty_response'), done], [meta, l1, { ...delta, trust: 'snapshot_fact' }, s, done],
        [meta, l0, { ...audit, component: 'unregistered' }, audit, direct, done],
    ]) expect(parse(bad)).toBeNull();
    for (const bad of [{ protocol: 'other' }, { generation_id: 'G0' }, { library_mode: 'v1' },
        { turn_id: '' }, { turn_id: 'a'.repeat(65) }]) {
        expect(parse([{ ...meta, ...bad }, l1, s, done])).toBeNull();
    }
    expect(parse([meta, l1, source([], 'empty_response'), done])).not.toBeNull();
    expect(parse([meta, l1, source([], 'no_candidates'), done])).not.toBeNull();
});

test('all audit fields required, false green and invalid nested conflicts never recover', () => {
    expect(parse([meta, l0, audit, direct, done])).not.toBeNull();
    for (const key of Object.keys(clean)) expect(validAudit({ ...clean, [key]: undefined })).toBe(false);
    for (const [k, value] of Object.entries({
        run_status: 'partial', archived_run_status: 'not_run', persisted: false, input_current: null,
        publish_confirmed: false, disk_state: 'unreadable', candidates_total: 0, judged_count: 1,
        failed_count: 1, pending_count: 1, total: 1, conflicts_count: 1, effective_conflicts_count: 1,
    })) {
        const bad = { ...audit, data: { ...audit.data, summary: { ...clean, [k]: value } } };
        expect(parse([meta, l0, bad, audit, direct, done])).toBeNull();
    }
    for (const key of ['contradictions', 'effective_contradictions']) {
        const bad = { ...audit, data: { ...audit.data, [key]: [{ doc_a: 'A', doc_b: 'B' }] } };
        expect(parse([meta, l0, bad, direct, done])).toBeNull();
    }
});

test('nested versions, related documents, relations, ontology and component trust', () => {
    const r = route('L0', [], 'A');
    const request = { query: '查看属性', context: { doc_id: 'A' } };
    const version = { ...doc('A'), first_generation_id: 'G1', is_current: true, approval_status: 'unreviewed', original_present: true };
    const rel = { type: 'supports', confidence: 1 };
    const related = { ...rel, doc_id: 'B', title: 'b', relations: [rel] };
    const profile = { type: 'component', component: 'doc_profile_card', trust: 'snapshot_derived',
        data: { doc: doc('A'), related_docs: [related], relations: [{ ...rel, source: 'A', target: 'B' }] } };
    const timeline = { type: 'component', component: 'doc_version_timeline', trust: 'snapshot_fact',
        data: { doc: doc('A'), versions: [version] } };
    for (const good of [profile, timeline]) expect(parse([meta, r, good, direct, done], request)).not.toBeNull();
    for (const patch of [{ related_docs: [related, related] }, { related_docs: [{ ...related, doc_id: 'A' }] },
        { related_docs: [{ ...related, relations: [] }] }, { related_docs: [{ ...related, relations: Array(11).fill(rel) }] },
        { relations: [{ source: '', target: 'B', ...rel }] }, { relations: [{ source: 'A', target: 'B', ...rel, confidence: Infinity }] }]) {
        expect(parse([meta, r, { ...profile, data: { ...profile.data, ...patch } }, direct, done], request)).toBeNull();
    }
    for (const patch of [{ first_generation_id: 'G0' }, { compile_id: 'C0' }, { doc_version_id: 'V0' },
        { original_present: 1 }, { char_count: -1 }, { approval_status: null }]) {
        const bad = { ...timeline, data: { doc: doc('A'), versions: [{ ...version, ...patch }] } };
        expect(parse([meta, r, bad, direct, done], request)).toBeNull();
    }
    const term = { type: 'component', component: 'ontology_term_card', trust: 'compiled_artifact',
        data: { term: '港口', parent: null, definition: '', children: ['码头'] } };
    expect(parse([meta, l0, term, direct, done])).not.toBeNull();
    expect(parse([meta, l0, { ...term, trust: 'snapshot_fact' }, direct, done])).toBeNull();
});

test('v1 inference edge badge, endpoint closure and seven trust labels', () => {
    const edge = { source: 'a', target: 'b', type: 'related', confidence: null, edge_origin: 'inferred', doc_id: null };
    const component = { type: 'component', component: 'entity_subgraph', trust: 'v1_compat',
        data: { term: 'a', neighbors: ['b'], edges: [edge], total_neighbors: 1, total_edges: 1 } };
    const v1 = { ...meta, library_mode: 'v1', generation_id: null };
    expect(parse([v1, l0, component, direct, done])).not.toBeNull();
    expect(parse([meta, l0, { ...component, trust: 'inferred_relation' }, direct, done])).not.toBeNull();
    for (const trust of ['snapshot_fact', 'compiled_artifact', 'v1_compat']) {
        expect(parse([meta, l0, { ...component, trust }, direct, done])).toBeNull();
    }
    for (const patch of [{ target: 'c' }, { edge_origin: 'extracted_with_doc' }, { confidence: NaN }]) {
        const bad = { ...component, data: { ...component.data, edges: [{ ...edge, ...patch }] } };
        expect(parse([v1, l0, bad, direct, done])).toBeNull();
    }
    expect(Object.keys(trustLabels)).toHaveLength(7);
    const onTerm = jest.fn();
    render(<ComponentCatalog item={component as WorkspaceComponent} onFocus={jest.fn()} onCompare={jest.fn()} onTerm={onTerm} />);
    expect(screen.getByText('推断边')).toBeVisible();
    fireEvent.click(screen.getByText('b'));
    expect(onTerm).toHaveBeenCalledWith('b');
});

test('UTF-8 split, EOF without separator and truncated stream', async () => {
    fetchMock.mockResolvedValueOnce(response(ok)).mockResolvedValueOnce(response(ok.slice(0, -1)));
    const stop = new AbortController();
    expect((await streamWorkspaceTurn(req, stop.signal)).text).toBe('回答');
    await expect(streamWorkspaceTurn(req, stop.signal)).rejects.toThrow();
});

test('explicit subset cannot add, duplicate or silently replace even excluded matrix rows', () => {
    const subset = route('L2', ['A', 'C']);
    const request = { query: '比较', context: { compare_doc_ids: ['A', 'B', 'A', 'C'], compare_versions: { B: 'V1' } } };
    const valid = [meta, subset, matrix(['A', 'C']), source(['A', 'C']), done];
    expect(parse(valid, request)).not.toBeNull();
    const m = matrix(['A', 'B', 'C']);
    m.data.docs[1].analysis_inclusion = 'excluded';
    m.data.included_refs.splice(1, 1);
    expect(parse([meta, subset, m, source(['A', 'C']), done], request)).toBeNull();
    const all = route('L2', ['A', 'B', 'C']);
    expect(parse([meta, all, m, source(['A', 'C']), done], request)).not.toBeNull();
    m.data.docs[1].doc_version_id = 'V2';
    expect(parse([meta, all, m, source(['A', 'C']), done], request)).toBeNull();
    expect(parse([meta, { ...subset, single_doc_focus: true }, ...valid.slice(2)], request)).toBeNull();
});

test('explicit original versions are captured before the stream starts and notice codes must be valid', () => {
    const request = { query: '比较', context: { compare_doc_ids: ab, compare_versions: { A: 'V2' } } };
    const stage = createWorkspaceTurn(request);
    request.context.compare_versions.A = 'V1';
    ok.forEach(stage.push);
    expect(stage.finish()).toBeNull();
    for (const notice of [{ code: 'version_changed', doc_id: 'C' }, { code: '__proto__', doc_id: 'A' }]) {
        expect(parse([meta, { ...l2, notices: [notice] }, ...ok.slice(2)], req)).toBeNull();
    }
});

test('abort also wakes a stalled reader and frees the stream lock', async () => {
    let wake!: (value: { done: boolean }) => void;
    const reader = { read: jest.fn(() => new Promise(resolve => { wake = resolve; })),
        cancel: jest.fn(async () => { wake({ done: true }); }), releaseLock: jest.fn() };
    fetchMock.mockResolvedValueOnce({ ok: true, body: { getReader: () => reader } });
    const controller = new AbortController();
    const run = streamWorkspaceTurn(auto, controller.signal);
    await Promise.resolve();
    expect(reader.read).toHaveBeenCalled();
    controller.abort();
    await expect(run).rejects.toHaveProperty('name', 'AbortError');
    expect(reader.cancel).toHaveBeenCalledTimes(1);
    expect(reader.releaseLock).toHaveBeenCalledTimes(1);
});

test('neighbor and edge limits, ordering, origins and truncation totals are checked', () => {
    const edges = ['b', 'c'].map(target => ({ source: 'a', target, type: 'part_of', confidence: 0.5,
        edge_origin: 'extracted_with_doc', doc_id: 'A' }));
    const data = { term: 'a', neighbors: ['b', 'c'], edges, total_neighbors: 2, total_edges: 2 };
    const item = { type: 'component', component: 'entity_subgraph', trust: 'compiled_artifact', data };
    expect(parse([meta, l0, item, direct, done])).not.toBeNull();
    for (const patch of [{ total_neighbors: 1 }, { total_edges: 0 }, { neighbors: ['c', 'b'] },
        { edges: edges.slice().reverse() }, { edges: Array(61).fill(edges[0]), total_edges: 99 },
        { neighbors: Array.from({ length: 41 }, (_, i) => String(i)), total_neighbors: 41 }]) {
        expect(parse([meta, l0, { ...item, data: { ...data, ...patch } }, direct, done])).toBeNull();
    }
});

test('navigation retains brand, fixed height, groups and unique frozen links', () => {
    const { container } = render(<NavBar />);
    const nav = screen.getByRole('navigation');
    expect(container.querySelector('header')).toHaveClass('h-14');
    expect(nav.querySelectorAll('a[href="/"]')).toHaveLength(1);
    expect(nav.querySelectorAll('a[href="/consistency"][title="稽核"]')).toHaveLength(1);
    expect(within(nav).getAllByRole('group')).toHaveLength(3);
    for (const label of ['知识库', '上传', '稽核', '工作台', '问答', '检索', '知识图谱', '本体', '实体']) {
        expect(within(nav).getByRole('link', { name: label })).toBeVisible();
    }
});

test.each(['ready', 'failed', 'gate', 'unverified'])('home keeps CTA through loading and %s', async state => {
    const overview = { ...meta, service_mode: 'ready', total_docs: 3, searchable_doc_count: 2, write_busy: false,
        recent_docs: [doc('A')], audit: { ...clean, clean_verified: state !== 'unverified' } };
    fetchMock.mockImplementation(async () => {
        if (state === 'failed') throw new TypeError();
        return state === 'gate' ? { ok: false, status: 503, json: async () => ({ detail: { code: 'recovery_required' } }) } :
            { ok: true, json: async () => overview };
    });
    render(<HomePage />);
    const cta = screen.getByRole('link', { name: '进入知识库' });
    expect(cta).toHaveAttribute('href', '/wiki');
    expect(screen.getByRole('heading', { level: 1 })).toBeVisible();
    expect(screen.getByRole('status')).toHaveTextContent('正在读取');
    await act(async () => {});
    expect(cta).toBeVisible();
    if (state === 'ready' || state === 'unverified') {
        expect(screen.getByText(/摄入时间/).closest('a')).toHaveAttribute('href', '/workspace?doc=A&ver=V1&cid=C1');
        expect(!!screen.queryByText(/未发现冲突/)).toBe(state === 'ready');
    } else expect(screen.getByRole('status')).toHaveTextContent(state === 'gate' ? '等待恢复' : '暂时无法');
});

test('DocHub carries the version and ontology keyboard events remain separate', async () => {
    const user = userEvent.setup();
    render(<DocHub doc={{ id: 'A', doc_version_id: 'V2', compile_id: 'C3' }} relatedDocs={[]} contradictions={[]} />);
    expect(screen.getByText('在工作台查证')).toHaveAttribute('href', '/workspace?doc=A&ver=V2&cid=C3');
    render(<OntologyTree nodes={[{ term: 'A&B', parent: null, children: [{ term: 'leaf', parent: 'A&B' }] }]} />);
    const toggle = screen.getByRole('button', { name: /A&B/ });
    const jump = screen.getAllByText('工作台')[0];
    expect(jump).toHaveAttribute('href', '/workspace?term=A%26B');
    expect(toggle.contains(jump)).toBe(false);
    for (const key of ['Enter', ' ']) fireEvent.keyDown(jump, { key });
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    toggle.focus();
    await user.keyboard('{Enter}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await user.keyboard(' ');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
});

function send(question: string) {
    fireEvent.change(screen.getByLabelText('查证问题'), { target: { value: question } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
}

async function renderAnswer(text: string) {
    fetchMock.mockResolvedValueOnce(response([meta, l1, { ...delta, text }, source(['A']), done]));
    render(<WorkspaceClient />);
    await act(async () => send('展示结果'));
    return screen.getByRole('article');
}

test('answer renders aligned GFM cells, inline Markdown and surrounding prose', async () => {
    const article = await renderAnswer([
        '表前说明',
        '| **项目** | 指标 | 依据 |',
        '| :--- | :---: | ---: |',
        '| 甲\\|乙 | `A\\|B` | [参考](https://a.com/ref) |',
        '丙 | **加粗**',
        '丁 | 12 | 13 | 多余列',
        '表后说明',
    ].join('\r\n'));
    const table = article.querySelector('table');
    expect(table).toBeInTheDocument();
    const headers = table!.querySelectorAll('thead th');
    const rows = table!.querySelectorAll<HTMLTableRowElement>('tbody tr');
    expect(headers).toHaveLength(3);
    expect(rows).toHaveLength(3);
    expect(headers[0].querySelector('strong')).toHaveTextContent('项目');
    const cells = rows[0].querySelectorAll('td');
    ['left', 'center', 'right'].forEach((textAlign, i) => {
        expect(headers[i]).toHaveStyle({ textAlign });
        expect(cells[i]).toHaveStyle({ textAlign });
    });
    expect(cells[0]).toHaveTextContent('甲|乙');
    expect(cells[1].querySelector('code')).toHaveTextContent('A|B');
    const link = within(cells[2]).getByRole('link', { name: '参考' });
    expect(link).toHaveAttribute('href', 'https://a.com/ref');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(rows[1].querySelector('strong')).toHaveTextContent('加粗');
    expect(Array.from(rows[1].cells, c => c.textContent)).toEqual(['丙', '加粗', '']);
    expect(Array.from(rows[2].cells, c => c.textContent)).toEqual(['丁', '12', '13']);
    expect(article).toHaveTextContent(/表前说明.*项目.*表后说明/);
    expect(article).not.toHaveTextContent(':---');
});

test('table headers and cells block HTML, images and unsafe links', async () => {
    const article = await renderAnswer([
        '[bad](javascript:alert(1)) | <img src=x onerror=alert(1)> | ![x](https://a.com/x.png)',
        '--- | --- | ---',
        '<script>alert(1)</script> | ![x](https://a.com/x.png) | [bad](javascript:alert(1))',
        '[bad](data:text/html,bad) | [bad](vbscript:bad) | <b>文本</b>',
    ].join('\n'));
    const table = article.querySelector('table');
    expect(table).toBeInTheDocument();
    expect(table!.querySelectorAll('img, script, a, b')).toHaveLength(0);
    expect(table).toHaveTextContent('文本');
});

test.each(['```', '~~~'])('answer skips tables inside %s fences and resumes after the closing fence', async fence => {
    const article = await renderAnswer([
        fence + fence[0] + 'md', fence, '    ' + fence.repeat(2), '代码 | 示例', '--- | ---', '甲 | 乙', fence.repeat(2),
        '名称 | 数量', '--- | ---:', '丙 | 3',
        fence, '代码 | 示例', '--- | ---', '丁 | 4',
    ].join('\n'));
    expect(article.querySelectorAll('table')).toHaveLength(1);
    expect(article.querySelector('table')).toHaveTextContent('丙');
    expect(article.querySelector('table')).not.toHaveTextContent(/代码|甲|丁/);
    expect(article.querySelectorAll('pre code')).toHaveLength(2);
});

test.each(['', '\n:--- | ---:', '\n甲 | 乙', '\n--- | --\n甲 | 乙', '\n--- | --- | ---\n甲 | 乙'])(
    'incomplete or malformed table stays ordinary Markdown (%j)', async suffix => {
        const article = await renderAnswer('名称 | 数量' + suffix);
        expect(article.querySelector('table')).toBeNull();
        expect(article).toHaveTextContent('名称 | 数量');
    },
);

test('partial stream renders Markdown without enabling links until the source is validated', async () => {
    const chunk = (...frames: unknown[]) => ({
        done: false, value: new TextEncoder().encode(frames.map(x => 'data: ' + JSON.stringify(x) + '\n\n').join('')),
    });
    let resume!: (data: unknown) => void;
    const waitForChunk = () => new Promise(resolve => { resume = resolve; });
    const text = '**说明**\n\n指标 | 依据\n--- | ---';
    const read = jest.fn().mockResolvedValueOnce(chunk(meta, l1, { ...delta, text }))
        .mockImplementationOnce(waitForChunk).mockImplementationOnce(waitForChunk).mockResolvedValue({ done: true });
    fetchMock.mockResolvedValueOnce({ ok: true, body: { getReader: () => ({ read, releaseLock: jest.fn() }) } });
    const { container } = render(<WorkspaceClient />);
    await act(async () => send('分段查证'));
    expect(container.querySelector('strong')).toHaveTextContent('说明');
    expect(screen.queryByRole('table')).toBeNull();
    await act(async () => resume(chunk({ ...delta, text: '\n数量 | [参考](https://a.com/ref)' })));
    expect(screen.getByRole('table')).toHaveTextContent('参考');
    expect(screen.queryByRole('link', { name: '参考' })).toBeNull();
    expect(screen.queryByRole('article')).toBeNull();
    await act(async () => resume(chunk(source(['A']), done)));
    expect(within(screen.getByRole('article')).getByRole('link', { name: '参考' })).toHaveAttribute('href', 'https://a.com/ref');
});

test('qa accepts a relevant doc_b outside the comparison selection and commits it to the conversation', async () => {
    const reply = [meta, route('L1', ['doc_a']), delta, source(['doc_b']), done];
    fetchMock.mockResolvedValueOnce(response(reply)).mockResolvedValueOnce(response(reply));
    render(<WorkspaceClient />);
    fireEvent.change(screen.getByLabelText('文档编号'), { target: { value: 'doc_a' } });
    fireEvent.click(screen.getByRole('button', { name: '加入对比' }));
    fireEvent.change(screen.getByLabelText('查证模式'), { target: { value: 'qa' } });
    await act(async () => send('问答查证'));
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).context).toMatchObject({
        mode_hint: 'qa', compare_doc_ids: ['doc_a'],
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('link', { name: /文档doc_b/ })).toHaveAttribute('href', '/wiki/doc_b');
    await act(async () => send('继续'));
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).history).toEqual([
        { role: 'user', content: '问答查证' }, { role: 'assistant', content: '回答' },
    ]);
});

test('A → empty → A aborts the old request, clears context and starts a fresh turn', async () => {
    jest.useFakeTimers();
    const key = 'doc=A&ver=V1&cid=C1';
    mockParams = key;
    let finishOld!: (value: unknown) => void;
    const reply = (text: string) => response([meta, route('L1', [], 'A'), { ...delta, text }, source(['A']), done]);
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }))
        .mockResolvedValueOnce(reply('新请求结果'));
    const ui = render(<WorkspaceClient />);
    act(() => { jest.runOnlyPendingTimers(); });
    const first = fetchMock.mock.calls[0][1];
    expect(first.signal.aborted).toBe(false);

    mockParams = '';
    ui.rerender(<WorkspaceClient />);
    act(() => { jest.runOnlyPendingTimers(); });
    expect(first.signal.aborted).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText('取消聚焦')).toBeNull();
    expect(screen.queryByRole('article')).toBeNull();

    mockParams = key;
    ui.rerender(<WorkspaceClient />);
    await act(async () => { jest.runOnlyPendingTimers(); });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const second = fetchMock.mock.calls[1][1];
    expect(second.signal).not.toBe(first.signal);
    expect(second.body).toEqual(first.body);
    await act(async () => finishOld(reply('旧请求结果')));
    expect(screen.getByRole('article')).toHaveTextContent('新请求结果');
    expect(screen.queryByText('旧请求结果')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
});

test('StrictMode, rapid A → B → A, preemption and real unmount cancel pending and active work', async () => {
    jest.useFakeTimers();
    mockParams = 'doc=A&ver=V1&cid=C1';
    fetchMock.mockImplementation(() => new Promise(() => {}));
    const view = <StrictMode><WorkspaceClient /></StrictMode>;
    const ui = render(view);
    act(() => { jest.runOnlyPendingTimers(); });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const first = fetchMock.mock.calls[0][1];
    expect(JSON.parse(first.body).context).toMatchObject({ doc_id: 'A', doc_version_id: 'V1', compile_id: 'C1' });
    mockParams = 'doc=B';
    ui.rerender(<StrictMode><WorkspaceClient /></StrictMode>);
    expect(first.signal.aborted).toBe(true);
    mockParams = 'doc=A';
    ui.rerender(<StrictMode><WorkspaceClient /></StrictMode>);
    act(() => { jest.runOnlyPendingTimers(); });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).context.doc_id).toBe('A');
    mockParams = 'term=test';
    ui.rerender(<StrictMode><WorkspaceClient /></StrictMode>);
    send('手动提问');
    act(() => { jest.runOnlyPendingTimers(); });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(JSON.parse(fetchMock.mock.calls[2][1].body).query).toBe('手动提问');
    ui.unmount();
    expect(fetchMock.mock.calls.every(([, init]) => init.signal.aborted)).toBe(true);
    const pending = render(<WorkspaceClient />);
    pending.unmount();
    act(() => { jest.runOnlyPendingTimers(); });
    expect(fetchMock).toHaveBeenCalledTimes(3);
});

test('invalid source never commits, retry succeeds, unsafe Markdown blocked and generation preserved', async () => {
    const text = '正文 [坏链接](javascript:bad) ![图](https://local.invalid/i) [参考](https://local.invalid/a)';
    const good = [meta, l1, { type: 'thought', step: 1, message: '核实' }, { ...delta, text }, source(['A']), done];
    fetchMock.mockResolvedValueOnce(response([meta, l1, delta, source([]), done]))
        .mockResolvedValueOnce(response(good))
        .mockResolvedValueOnce(response([{ ...meta, generation_id: 'G2' }, l1, delta, source(['B']), done]));
    const ui = render(<WorkspaceClient />);
    send('第一次');
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText('回答')).toBeNull();
    fireEvent.click(screen.getByText('重试'));
    expect(await screen.findByText('L1 · G1')).toBeVisible();
    expect(ui.container.querySelector('img')).toBeNull();
    expect(screen.queryByRole('link', { name: '坏链接' })).toBeNull();
    expect(screen.getByRole('link', { name: '参考' })).toHaveAttribute('rel', 'noopener noreferrer');
    send('继续');
    expect(await screen.findByText(/历史轮次/)).toBeVisible();
    expect(JSON.parse(fetchMock.mock.calls[2][1].body).history).toEqual([
        { role: 'user', content: '第一次' }, { role: 'assistant', content: text },
    ]);
});

test('late completion after manual takeover cannot overwrite a newer turn', async () => {
    let resolve!: (value: unknown) => void;
    fetchMock.mockImplementationOnce(() => new Promise(r => { resolve = r; }))
        .mockResolvedValueOnce(response([meta, l1, delta, source(['B']), done]));
    render(<WorkspaceClient />);
    send('上一轮');
    send('新轮次');
    expect(await screen.findByText('新轮次')).toBeVisible();
    await act(async () => resolve(response([meta, l1, delta, source(['A']), done])));
    expect(screen.queryByText('上一轮')).toBeNull();
    expect(screen.getByText(/文档B/)).toBeVisible();
});
