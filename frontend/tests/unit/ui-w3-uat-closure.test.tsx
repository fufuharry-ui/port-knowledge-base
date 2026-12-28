import '@testing-library/jest-dom';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { renderToStaticMarkup } from 'react-dom/server.node';
import { TextDecoder, TextEncoder } from 'util';
import RootLayout from '@/app/layout';
import HomePage from '@/app/page';
import WikiPage from '@/app/wiki/page';
import EvidenceDrawer from '@/components/workspace/EvidenceDrawer';
import WorkspaceClient from '@/components/workspace/WorkspaceClient';
import { loadSessions, newSession, saveSession } from '@/lib/workspace-storage';
import {
    beginAuditObservation, createWorkspaceTurn, finishAuditObservation, newObservation, observeRoute,
    streamWorkspaceTurn, validOverview, type DisplayTurn,
} from '@/lib/workspace-stream';

const original = { fetch: global.fetch, TextDecoder: global.TextDecoder };
const fetchMock = jest.fn();
const json = (data: unknown) => ({ ok: true, json: async () => data });

beforeEach(() => {
    fetchMock.mockReset();
    Object.assign(global, { fetch: fetchMock, TextDecoder });
});
afterEach(() => {
    jest.restoreAllMocks();
    jest.useRealTimers();
    localStorage.clear();
    window.history.replaceState(null, '', '/');
    Object.assign(global, original);
});

test('D1 drawer and backdrop are separate body portals above navigation and return focus', () => {
    fetchMock.mockReturnValue(new Promise(() => {}));
    const close = jest.fn();
    const opener = <button>核对原文</button>;
    const ui = render(<main>{opener}</main>);
    const previous = screen.getByText('核对原文');
    previous.focus();
    ui.rerender(<main>{opener}<EvidenceDrawer request={{ doc_id: 'a' }} issue={() => 1}
        observe={jest.fn()} onClose={close} /></main>);
    const dialog = screen.getByRole('dialog', { name: '提取正文核验抽屉' });
    const backdrop = screen.getByTestId('evidence-drawer-backdrop');
    expect(dialog.parentElement).toBe(document.body);
    expect(backdrop.parentElement).toBe(document.body);
    expect(ui.container.querySelector('main')).not.toContainElement(dialog);
    expect(backdrop).toHaveClass('z-[240]');
    expect(dialog).toHaveClass('z-[250]', 'overflow-hidden');
    expect(within(dialog).getByRole('status').parentElement).toHaveClass('overflow-y-auto');
    const button = within(dialog).getByRole('button', { name: '关闭' });
    expect(button).toHaveFocus();
    fireEvent.click(within(dialog).getByRole('heading'));
    expect(close).not.toHaveBeenCalled();
    fireEvent.click(backdrop);
    expect(close).toHaveBeenCalledTimes(1);
    fireEvent.click(button);
    expect(close).toHaveBeenCalledTimes(2);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(close).toHaveBeenCalledTimes(3);
    ui.rerender(<main>{opener}</main>);
    expect(previous).toHaveFocus();
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true);
    expect(screen.queryByRole('dialog')).toBeNull();
});

test('D3 layout keeps main stacking context without remote fonts', () => {
    const markup = renderToStaticMarkup(<RootLayout>离线</RootLayout>);
    expect(markup).toMatch(/<main[^>]*z-index:1/);
    expect(markup).not.toMatch(/fonts\.(googleapis|gstatic)\.com/);
});

const audit = {
    run_id: 'r', run_status: 'completed', archived_run_status: 'completed', persisted: true,
    publish_confirmed: true, input_current: true, disk_state: 'confirmed', candidates_total: 1,
    candidates_checked: 1, judged_count: 1, failed_count: 0, pending_count: 0, total: 0, conflicts_count: 0,
    effective_conflicts_count: 0, last_updated: null, clean_verified: true,
} as const;
const overview = {
    library_mode: 'v1', generation_id: null, service_mode: 'ready', write_busy: null,
    total_docs: 6, searchable_doc_count: 3, audit, recent_docs: [],
};
const counts = { compiled: 3, pending: 2, error: 1 };

test('D4 optional counts allow V1 drift and enforce V2 agreement', () => {
    const v2 = { ...overview, library_mode: 'v2_active', generation_id: 'G2' };
    for (const value of [overview, v2]) {
        expect(validOverview(value)).toBe(true);
        expect(validOverview({ ...value, status_counts: counts })).toBe(true);
        for (const bad of [null, {}, { pending: 1, error: 0 }, ...[-1, 0.1, 4, '1', 2 ** 53, NaN]
            .map(pending => ({ ...counts, pending }))]) {
            expect(validOverview({ ...value, status_counts: bad })).toBe(false);
        }
    }
    for (const drift of [{ ...counts, compiled: 2 }, { ...counts, pending: 1 }, { ...counts, compiled: 2, error: 2 }]) {
        expect(validOverview({ ...overview, status_counts: drift })).toBe(true);
        expect(validOverview({ ...v2, status_counts: drift })).toBe(false);
    }
});

test('D4 home links positive groups, preserves audit and hides zero groups on refresh', async () => {
    fetchMock.mockResolvedValueOnce(json({ ...overview, status_counts: counts }))
        .mockResolvedValueOnce(json({ ...overview, status_counts: { compiled: 3, pending: 0, error: 0 } }));
    render(<HomePage />);
    expect(await screen.findByRole('link', { name: /待编译 2/ })).toHaveAttribute('href', '/wiki?status=pending');
    expect(screen.getByRole('link', { name: /历史异常 1/ })).toHaveAttribute('href', '/wiki?status=error');
    expect(screen.getByRole('link', { name: /稽核完成/ })).toHaveAttribute('href', '/consistency');
    fireEvent.click(screen.getByLabelText('刷新概况'));
    await screen.findByText(/稽核完成/);
    expect(screen.queryByRole('link', { name: /待编译|历史异常/ })).toBeNull();
});

function index(...statuses: string[]) {
    return json({ total_docs: statuses.length, documents: statuses.map(status => ({ id: 'doc-' + status, status })) });
}

test('D4 URL filter, pushState deduplication, popstate and unfiltered polling', async () => {
    jest.useFakeTimers();
    window.history.replaceState(null, '', '/wiki?status=error&keep=1#top');
    const push = jest.spyOn(window.history, 'pushState');
    fetchMock.mockResolvedValueOnce(index('compiled', 'raw', 'compiling', 'legacy_raw', 'legacy_error', 'error'))
        .mockResolvedValueOnce(index('compiled'));
    render(<WikiPage />);
    await screen.findByText('doc-legacy_error');
    expect(screen.getAllByTestId('wiki-card')).toHaveLength(2);
    expect(screen.getByTestId('pending-count')).toHaveTextContent('3');
    expect(screen.getByTestId('doc-count')).toHaveTextContent('6');
    const pending = screen.getByRole('button', { name: /待编译 3/ });
    fireEvent.click(pending);
    fireEvent.click(pending);
    expect(push).toHaveBeenCalledTimes(1);
    expect(window.location.search).toBe('?status=pending&keep=1');
    expect(window.location.hash).toBe('#top');
    expect(screen.getAllByTestId('wiki-card')).toHaveLength(3);
    expect(screen.getByText('doc-legacy_raw')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /已编译 1/ }));
    expect(screen.getAllByTestId('wiki-card')).toHaveLength(1);
    expect(screen.getByText('doc-compiled')).toBeInTheDocument();
    act(() => {
        window.history.replaceState(null, '', '/wiki?status=error');
        window.dispatchEvent(new PopStateEvent('popstate'));
    });
    expect(push).toHaveBeenCalledTimes(2);
    expect(screen.getByText('doc-error')).toBeInTheDocument();
    expect(screen.getByTestId('compiling-hint')).toBeInTheDocument();
    await act(async () => { jest.advanceTimersByTime(3000); });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('pending-count')).toHaveTextContent('0');
    expect(screen.queryByTestId('compiling-hint')).toBeNull();
    expect(screen.queryByTestId('empty-state')).toBeNull();
    fireEvent.click(within(screen.getByTestId('filter-empty-state')).getByText('查看全部'));
    expect(window.location.search).toBe('');
    expect(screen.getByText('doc-compiled')).toBeInTheDocument();
});

test('D4 true empty state remains distinct under a filter', async () => {
    window.history.replaceState(null, '', '/wiki?status=pending');
    fetchMock.mockResolvedValueOnce(index());
    render(<WikiPage />);
    expect(await screen.findByTestId('empty-state')).toBeInTheDocument();
    expect(screen.queryByTestId('filter-empty-state')).toBeNull();
});

const req = { query: '查证' };
const meta = { type: 'meta', protocol: 'workspace_stream_v1', turn_id: '1',
    library_mode: 'v2_active', generation_id: 'G2' } as const;
const route: DisplayTurn['route'] = {
    type: 'route', level: 'L1', single_doc_focus: false, notices: [],
    resolved_context: { doc_id: null, term: null, has_explicit_compare: false, explicit_compare_valid_ids: [] },
};
const thought = { type: 'thought', step: 1, message: '正在检索候选文档…' };
const source = { type: 'source', evidence_status: 'no_candidates', sources: [] };
const done = { type: 'done', completed: true };

function parse(...frames: unknown[]) {
    const turn = createWorkspaceTurn(req);
    frames.forEach(frame => turn.push(frame));
    return turn.finish();
}

test('D5 progress header and streamed order before route', async () => {
    const bytes = new TextEncoder().encode([meta, thought, route, source, done]
        .map(frame => 'data: ' + JSON.stringify(frame) + '\n\n').join(''));
    const reader = { read: jest.fn().mockResolvedValueOnce({ value: bytes, done: false })
        .mockResolvedValueOnce({ done: true }), releaseLock: jest.fn() };
    fetchMock.mockResolvedValueOnce({ ok: true, body: { getReader: () => reader } });
    const progress = jest.fn();
    const result = await streamWorkspaceTurn(req, new AbortController().signal, progress);
    expect(fetchMock.mock.calls[0][1].headers['X-Workspace-Progress']).toBe('1');
    expect(progress.mock.calls.map(([frame]) => frame.type)).toEqual(['meta', 'thought', 'route']);
    expect(result.route).toEqual(route);
});

test('D5 positive safe step, bounded Unicode message, per-turn limit and terminal ordering', () => {
    const full = { ...thought, message: '🚢'.repeat(200) };
    expect(parse(meta, ...Array(19).fill(thought), route, full, source, done)).not.toBeNull();
    expect(parse(meta, ...Array(20).fill(thought), route, full, source, done)).toBeNull();
    for (const invalid of [{ message: ' ' }, { message: 1 }, { message: full.message + 'a' },
        ...[0, -1, 0.5, '1', 2 ** 53].map(step => ({ step }))]) {
        expect(parse(meta, { ...thought, ...invalid }, route, source, done)).toBeNull();
    }
    expect(parse(thought, meta, route, source, done)).toBeNull();
    expect(parse(meta, thought, source, done)).toBeNull();
    for (const end of [[source], [{ type: 'error' }], [source, done]]) {
        const notify = jest.fn();
        const turn = createWorkspaceTurn(req, notify);
        [meta, route, ...end, thought, done].forEach(frame => turn.push(frame));
        expect(turn.finish()).toBeNull();
        expect(notify.mock.calls.map(([x]) => x.type)).toEqual(['meta', 'route']);
    }
});

test('D5 interruption after progress leaves the pending audit invalidated', () => {
    const probe = { query: '稽核状态' };
    const obs = newObservation();
    beginAuditObservation(obs, 2, probe);
    const turn = createWorkspaceTurn(probe, frame => {
        if (frame.type === 'route') observeRoute(obs, 2, frame.level);
    });
    turn.push(meta);
    turn.push(thought);
    expect(obs.pending_audit_probe_seq).toBe(2);
    expect(turn.finish()).toBeNull();
    finishAuditObservation(obs, 2);
    expect(obs.audit_invalidated).toBe(true);
    expect(obs.latest_audit_issued_seq).toBe(2);
});

test('D5 a refresh offers the latest local session and never restores a live clean audit', async () => {
    const turn: DisplayTurn = {
        question: '查看稽核状态', context: { mode_hint: 'direct' }, origin: 'live', issuedSeq: 1,
        meta, route: { ...route, level: 'L0' }, text: '',
        source: { type: 'source', evidence_status: 'direct_tool', sources: [] },
        components: [{ type: 'component', component: 'audit_status_card', trust: 'audit_store_projection',
            data: { summary: audit, contradictions: [], effective_contradictions: [] } }],
    };
    expect((await saveSession({ ...newSession(), turns: [turn] })).status).toBe('saved');
    expect(loadSessions().sessions[0].turns[0].origin).toBe('restored');
    render(<WorkspaceClient />);
    const restore = await screen.findByRole('button', { name: '恢复最近会话' });
    expect(screen.queryByRole('article')).toBeNull();
    fireEvent.click(restore);
    expect(screen.getByRole('article')).toHaveTextContent('历史记录，需重新查证');
    expect(screen.queryByText(/已核实，未发现冲突/)).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
});
