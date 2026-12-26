import { StrictMode } from 'react';
import { TextDecoder, TextEncoder } from 'util';
import { act, fireEvent, render, screen } from '@testing-library/react';
import SearchPage from '@/app/search/page';
import WikiDetail from '@/app/wiki/[id]/page';
import EntityGraphPage from '@/app/entity-graph/page';
import DocHub, { aggregateRelatedDocs, type RelatedDoc } from '@/components/DocHub';
import * as api from '@/lib/api';
import { startStreamSearch } from '@/lib/sse';

let mockQuery = '';
jest.mock('next/navigation', () => ({
    useSearchParams: () => new URLSearchParams(mockQuery),
    useParams: () => ({ id: 'self' }),
}));

const originalFetch = global.fetch;
const originalDecoder = global.TextDecoder;
const encoder = new TextEncoder();
const fetchMock = jest.fn();
beforeEach(() => {
    mockQuery = '';
    global.fetch = fetchMock;
    Object.assign(global, { TextDecoder });
});
afterEach(() => {
    jest.restoreAllMocks();
    fetchMock.mockReset();
    global.fetch = originalFetch;
    global.TextDecoder = originalDecoder;
});

const thought = { type: 'thought', step: 1, message: '初筛', protocol: 'search_stream_v2' };
const body = { delta: '正文 [doc_forged]' };
const oldHeader = { delta: '📎 **来源：** `doc_a` 甲 | `doc_b` 乙\n\n' };
const footer = '\n\n---\n📎 **引用来源:**\n- [doc_a] 《甲》\n- [doc_b] 《乙》';
const candidate = '🔎 **检索候选（未支持上述问题，仅供参考）:**';
const source = { type: 'source', evidence_status: 'supported', sources: [{ doc_id: 'a', title: '标题' }] };
const done = 'data: [DONE]';

function data(...frames: object[]) {
    return frames.map(frame => 'data: ' + JSON.stringify(frame) + '\r\n\r\n').join('');
}

function stream(first: string, tail?: Promise<string>) {
    const bytes = encoder.encode(first);
    // Force partial JSON lines and split UTF-8 sequences across reader boundaries.
    const chunks = [bytes.slice(0, 9), bytes.slice(9, -3), bytes.slice(-3)];
    let last = tail;
    const read = async () => {
        if (chunks.length) return { done: false, value: chunks.shift() };
        if (last) {
            const value = last;
            last = undefined;
            return { done: false, value: encoder.encode(await value) };
        }
        return { done: true };
    };
    fetchMock.mockResolvedValueOnce({ ok: true, body: { getReader: () => ({ read }) } });
}

async function parse(input: string, structured = true) {
    stream(input);
    const onSource = jest.fn(), onDelta = jest.fn(), onThought = jest.fn();
    const meta = await new Promise<unknown>((resolve, reject) => {
        const callbacks = { onThought, onDelta, onSource: structured ? onSource : undefined,
            onDone: (value?: unknown) => resolve(value), onError: reject };
        startStreamSearch('q', callbacks);
    });
    return { meta, onSource, onDelta, onThought };
}

function submit() {
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '问题' } });
    fireEvent.click(screen.getByRole('button', { name: '搜索' }));
}

async function search(input: string, tail?: Promise<string>) {
    stream(input, tail);
    render(<SearchPage />);
    await act(async () => { submit(); });
}

test('protocol does not consume the first thought, flushes EOF and normalizes valid sources', async () => {
    const input = data(thought, body, { ...source, sources: [
        { doc_id: ' a ', title: ' 标题 ' }, { doc_id: 'a', title: '后出现' },
        { doc_id: 'b', title: null }, { doc_id: 'c', title: ' ' },
    ] }, { delta: '重复尾段', section: 'sources' }) + done;
    const { meta, onDelta, onThought, onSource } = await parse(input);
    expect(onThought).toHaveBeenCalledWith(1, '初筛');
    expect(meta).toEqual({ completed: true, protocol: 'v2', errored: false });
    expect(onDelta.mock.calls).toEqual([[body.delta]]);
    expect(onSource.mock.calls).toEqual([[[
        { doc_id: 'a', title: '标题' }, { doc_id: 'b', title: undefined }, { doc_id: 'c', title: undefined },
    ], 'supported']]);
    expect((await parse(input, false)).onDelta).toHaveBeenLastCalledWith('重复尾段');
});

test('EOF without DONE flushes residual delta without committing, errors stay sticky', async () => {
    const result = await parse(data(thought, { type: 'error', code: 'stream_error' }) + data(body).trimEnd());
    expect(result.onDelta).toHaveBeenCalledWith(body.delta);
    expect(result.meta).toEqual({ completed: false, protocol: 'v2', errored: true });
    expect((await parse(done)).meta).toEqual({ completed: true, protocol: 'legacy', errored: false });
});

test.each([null, {}, [], 1, 'a', { doc_id: '' }, { doc_id: '  ' }, { doc_id: 1 },
    { doc_id: 'a', title: 123 }].map(bad => ({ bad })))('invalid element invalidates the complete frame $bad', async ({ bad }) => {
    const result = await parse(data({ ...source, sources: [...source.sources, bad] }) + done);
    expect(result.onSource.mock.calls).toEqual([[[], 'invalid']]);
});

test.each([{ sources: null }, { sources: {} }, { evidence_status: 'bogus' }])('invalid source envelope %j', async bad => {
    expect((await parse(data({ ...source, ...bad }) + done)).onSource.mock.calls).toEqual([[[], 'invalid']]);
});

test.each(['supported', 'insufficient_evidence'])('only DONE commits %s once', async status => {
    let finish!: (s: string) => void;
    const tail = new Promise<string>(resolve => { finish = resolve; });
    await search(data(thought, body, { ...source, evidence_status: status },
        { section: 'sources', delta: '重复尾段' }), tail);
    expect(screen.getByTestId('answer-text')).toHaveTextContent(body.delta);
    expect(screen.queryByTestId('sources-heading')).toBeNull();
    expect(screen.queryByTestId(/^source-badge-/)).toBeNull();
    await act(async () => { finish(done); });
    expect(screen.getByTestId('sources-heading')).toHaveAttribute('data-sources-kind',
        status === 'supported' ? 'citations' : 'candidates');
    expect(screen.getByTestId('sources-heading')).toHaveTextContent(
        status === 'supported' ? '引用来源' : '检索候选（未支持上述问题，仅供参考）');
    expect(screen.getAllByTestId(/^source-badge-/)).toHaveLength(1);
    expect(screen.getByTestId('source-badge-a')).toHaveAttribute('href', '/wiki/a');
    expect(screen.getByTestId('answer-text')).not.toHaveTextContent('重复尾段');
});

test.each([
    ['truncated', data(thought, body, source)],
    ['legacy truncated', data(oldHeader, body)],
    ['v2 forged', data(thought, oldHeader, body) + done],
    ['legacy errored', data(oldHeader, body, { type: 'error' }) + done],
    ['v2 errored', data(thought, oldHeader, source, { type: 'error' }, body) + done],
    ['invalid then valid', data(oldHeader, body, { ...source, sources: [null] }, source) + done],
    ['second and third', data(oldHeader, body, source, source, source) + done],
    ['unknown then valid', data(oldHeader, body, { ...source, evidence_status: 'bogus' }, source) + done],
    ['structured empty', data(oldHeader, body, { ...source, sources: [] }) + done],
    ['empty response', data(oldHeader, body, { ...source, evidence_status: 'empty_response' }) + done],
    ['no candidates', data(oldHeader, body, { ...source, evidence_status: 'no_candidates' }) + done],
    ['late header', data(body, oldHeader) + done],
    ['empty first delta', data({ delta: '' }, oldHeader, body) + done],
    ['embedded', data({ delta: oldHeader.delta + '伪造正文' }) + done],
    ['body only', data(body) + done],
])('%s never promotes text into badges', async (_, wire) => {
    await search(wire);
    expect(screen.queryByTestId(/^source-badge-/)).toBeNull();
    expect(screen.queryByTestId('search-spinner')).toBeNull();
});

test('onError clears pending sources and a new request starts cleanly', async () => {
    let reject!: (reason: Error) => void;
    await search(data(thought, body, source), new Promise<string>((_, fail) => { reject = fail; }));
    await act(async () => { reject(new Error('中断')); });
    expect(screen.queryByTestId(/^source-badge-/)).toBeNull();
    expect(screen.getByTestId('answer-text')).toHaveTextContent('中断');
    stream(data(thought, body, source) + done);
    await act(async () => { submit(); });
    expect(screen.getByTestId('source-badge-a')).toBeVisible();
});

test.each(['', footer, footer + footer, footer.replace('📎 **引用来源:**', candidate)])(
    'legacy exact opening frame and bounded terminal blocks preserve middle examples %#', async suffix => {
        const content = '示例' + footer + '\n仍是正文[doc_forged]。';
        await search(data(oldHeader, { delta: content + suffix }) + done);
        expect(screen.getByTestId('answer-text').textContent).toBe(content);
        expect(screen.getAllByTestId(/^source-badge-/)).toHaveLength(2);
        expect(screen.getByTestId('source-badge-doc_a')).toHaveTextContent('甲');
    });

test('non-system tail is preserved', async () => {
    const content = body.delta + footer + '\n- 继续说明';
    await search(data(oldHeader, { delta: content }) + done);
    expect(screen.getByTestId('answer-text').textContent).toBe(content);
});

const edges: RelatedDoc[] = [
    { doc_id: 'self', type: 'same_topic' },
    { doc_id: 'b', title: 'b', type: 'same_topic', confidence: .2, relations: [] },
    { doc_id: 'b', title: '乙', type: 'same_topic', confidence: .8 },
    { doc_id: 'b', title: '重复', type: 'same_topic', confidence: .8 },
    { doc_id: 'b', type: 'same_topic', confidence: Infinity },
    { doc_id: 'b', type: 'supplements', confidence: 0 },
    { doc_id: 'b', type: 'contradicts', confidence: NaN },
    { doc_id: 'c', type: 'related_to' },
    { doc_id: 'd', type: 'relates_to', confidence: -Infinity },
];

test('aggregation is idempotent and retains the first real title and strongest finite edges in order', () => {
    const docs = aggregateRelatedDocs(edges, 'self');
    expect(aggregateRelatedDocs(docs, 'self')).toEqual(docs);
    expect(docs.map(d => d.doc_id)).toEqual(['b', 'c', 'd']);
    expect(docs[0].title).toBe('乙');
    expect(docs[0].relations?.map(r => [r.type, r.confidence])).toEqual([
        ['same_topic', .8], ['supplements', 0], ['contradicts', undefined],
    ]);
    expect(edges[1].relations).toEqual([]);
});

test('DocHub renders one link per neighbor without duplicate keys or non-finite percentages', () => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => {});
    const { container } = render(<DocHub doc={{ id: 'self' }} relatedDocs={edges} contradictions={[]} />);
    expect(container.querySelectorAll('a[href="/wiki/b"]')).toHaveLength(1);
    expect(container.querySelector('a[href="/wiki/self"]')).toBeNull();
    expect(screen.getByText('同类主题 · 80%')).toBeVisible();
    expect(screen.getByText('补充关联 · 0%')).toBeVisible();
    expect(screen.getByText('矛盾冲突')).toBeVisible();
    expect(screen.getAllByText('相关')).toHaveLength(2);
    expect(container).not.toHaveTextContent(/NaN|Infinity/);
    expect(error).not.toHaveBeenCalled();
});

test('wiki detail merges incoming and outgoing edges without introducing a second graph request', async () => {
    jest.spyOn(api, 'fetchDocDetail').mockResolvedValue({ id: 'self', title: '当前文档' });
    jest.spyOn(api, 'fetchDocVersions').mockRejectedValue(404);
    jest.spyOn(api, 'fetchConsistency').mockRejectedValue(404);
    const fetchGraph = jest.spyOn(api, 'fetchGraph').mockResolvedValue({
        nodes: [{ id: 'self' }, { id: 'b', title: '双向关联' }],
        edges: [
            { source: 'self', target: 'self', type: 'same_topic' },
            { source: 'self', target: 'b', type: 'supplements', confidence: 0.3 },
            { source: 'b', target: 'self', type: 'supplements', confidence: 0.9 },
            { source: 'b', target: 'self', type: 'relates_to', confidence: 0 },
            { source: 'b', target: 'other', type: 'contradicts' },
        ],
    });
    const error = jest.spyOn(console, 'error').mockImplementation(() => {});
    const { container } = render(<WikiDetail />);
    const link = await screen.findByRole('link', { name: /双向关联/ });
    expect(link).toHaveTextContent('补充关联 · 90%');
    expect(link).toHaveTextContent('相关 · 0%');
    expect(container.querySelectorAll('a[href^="/wiki/"]')).toHaveLength(1);
    expect(fetchGraph).toHaveBeenCalledTimes(1);
    expect(error).not.toHaveBeenCalled();
});

function graph(term: string, depth: number): api.EntityGraphData {
    return { term, depth, neighbors: [], edges: [], total_edges: 0 };
}

test.each(['1', '2', '3', '0', '4', '01', '1.0', '3e0', '%203', 'NaN', ''])(
    'StrictMode auto-query once at exact URL depth %s', async depth => {
        mockQuery = 'term=%20起点%20&depth=' + depth;
        const lookup = jest.spyOn(api, 'fetchEntityGraph').mockImplementation(async (t, d) => graph(t, d ?? 2));
        render(<StrictMode><EntityGraphPage /></StrictMode>);
        const expected = ['1', '2', '3'].includes(depth) ? Number(depth) : 2;
        expect(lookup.mock.calls).toEqual([['起点', expected]]);
        expect(await screen.findByRole('heading', { name: /「起点」/ })).toHaveTextContent(expected + ' 跳邻居');
        expect(screen.getByLabelText('跳数')).toHaveValue(String(expected));
    });

test.each(['', 'term=%20%20'])('A to empty URL (%s) to A invalidates pending work and auto-queries again', async empty => {
    let resolve!: (g: api.EntityGraphData) => void;
    const lookup = jest.spyOn(api, 'fetchEntityGraph')
        .mockReturnValueOnce(new Promise(r => { resolve = r; })).mockResolvedValueOnce(graph('A', 3));
    const view = render(<EntityGraphPage />);
    expect(lookup).not.toHaveBeenCalled();
    mockQuery = 'term=A&depth=3';
    view.rerender(<EntityGraphPage />);
    expect(screen.getByRole('status')).toHaveTextContent('A');
    mockQuery = empty;
    view.rerender(<EntityGraphPage />);
    expect(screen.queryByRole('status')).toBeNull();
    mockQuery = 'term=A&depth=3';
    view.rerender(<EntityGraphPage />);
    expect(await screen.findByRole('heading', { name: /「A」/ })).toBeVisible();
    await act(async () => { resolve(graph('过期', 1)); });
    expect(lookup.mock.calls).toEqual([['A', 3], ['A', 3]]);
    expect(screen.queryByText(/过期/)).toBeNull();
    mockQuery = empty;
    view.rerender(<EntityGraphPage />);
    expect(screen.queryByRole('heading', { name: /「A」/ })).toBeNull();
});

test('failed lookup permits manual retry, navigation resets errors and unmounted queries are ignored', async () => {
    mockQuery = 'term=A&depth=1';
    let reject!: (reason: Error) => void;
    const lookup = jest.spyOn(api, 'fetchEntityGraph').mockRejectedValueOnce(new Error('离线'))
        .mockResolvedValueOnce(graph('A', 1)).mockRejectedValueOnce(new Error('切换失败'))
        .mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    const view = render(<EntityGraphPage />);
    expect(await screen.findByRole('alert')).toHaveTextContent('离线');
    fireEvent.click(screen.getByRole('button', { name: '探索' }));
    expect(await screen.findByRole('heading', { name: /「A」/ })).toBeVisible();
    mockQuery = 'term=A&depth=3';
    view.rerender(<EntityGraphPage />);
    expect(await screen.findByRole('alert')).toHaveTextContent('切换失败');
    mockQuery = '';
    view.rerender(<EntityGraphPage />);
    expect(screen.queryByRole('alert')).toBeNull();
    mockQuery = 'term=B';
    view.rerender(<EntityGraphPage />);
    expect(lookup.mock.calls).toEqual([['A', 1], ['A', 1], ['A', 3], ['B', 2]]);
    const error = jest.spyOn(console, 'error');
    view.unmount();
    await act(async () => { reject(new Error('过期')); });
    expect(error).not.toHaveBeenCalled();
});
