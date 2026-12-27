import '@testing-library/jest-dom';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { TextDecoder, TextEncoder } from 'util';
import Markdown from 'react-markdown';
import WorkspaceClient, { Answer } from '@/components/workspace/WorkspaceClient';
import EvidenceDrawer from '@/components/workspace/EvidenceDrawer';
import ComponentCatalog from '@/components/workspace/ComponentCatalog';
import { fetchWorkspaceEvidence, type WorkspaceEvidenceData, type WorkspaceEvidenceRequest,
    type WorkspaceTurnRequest, type WorkspaceDocument } from '@/lib/api';
import { auditQualification, beginAuditObservation, createWorkspaceTurn, finishAuditObservation,
    matchEvidenceSection, newObservation, observeRoute, recordGenerationObservation, toWorkspaceContext,
    validStoredTurn, validWorkspaceEvidence, type DisplayTurn, type WorkspaceComponent } from '@/lib/workspace-stream';
import { clearSessions, deleteSession, loadSessions, newSession, saveSession, SESSION_KEY } from '@/lib/workspace-storage';
import { downloadReviewSheet, reviewRows, reviewSheet, sanitizeBlock, sanitizeCell } from '@/lib/review-sheet';

jest.mock('react-markdown', () => process.getBuiltinModule('node:module').createRequire(__filename)('react-markdown'));
jest.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }));

const mockFetch = jest.fn();
const originalScroll = HTMLElement.prototype.scrollIntoView;
const original = { fetch: global.fetch, TextDecoder: global.TextDecoder };
const locks = Object.getOwnPropertyDescriptor(navigator, 'locks');
beforeEach(() => {
    localStorage.clear();
    mockFetch.mockReset();
    HTMLElement.prototype.scrollIntoView = jest.fn();
    Object.assign(global, { fetch: mockFetch, TextDecoder });
    Object.defineProperty(navigator, 'locks', { value: undefined, configurable: true });
});
afterEach(() => {
    jest.restoreAllMocks();
    HTMLElement.prototype.scrollIntoView = originalScroll;
    localStorage.clear();
    Object.assign(global, original);
    if (locks) Object.defineProperty(navigator, 'locks', locks);
    else Reflect.deleteProperty(navigator, 'locks');
});

const doc = (doc_id = 'a'): WorkspaceDocument => ({
    doc_id, title: '港口' + doc_id, doc_version_id: 'V2', compile_id: 'C3', searchable: true,
    status: 'compiled', ingested_at: null, source_type: 'txt', char_count: 1001,
});
const request = { doc_id: 'a', limit: 1000 };
const section = (title: string, char_start = 0) => ({ title, char_start, char_end: char_start + [...title].length + 2 });
function pageData(gen = 'G3', offset = 0): WorkspaceEvidenceData {
    const body = ('🚀'.repeat(1000) + '# 结论').slice(offset * 2);
    const slice = [...body].slice(0, 1000).join('');
    return {
        library_mode: 'v2_active', generation_id: gen, doc: doc(), content_kind: 'extracted_text',
        original_present: true, summary: { trust: 'compiled_artifact', abstract: '摘要' },
        requested_ver_matched: null, requested_cid_matched: null, notices: [],
        body_available: true, total_chars: 1004, body_sha256: 'a'.repeat(64), body_slice: slice,
        slice_chars: [...slice].length, limit: 1000, offset, has_more: offset === 0, next_offset: offset ? null : 1000,
        sections: [section('结论', 1000)], sections_truncated: false, matched_section: null, section_ambiguous: false,
    };
}
const json = (data: unknown) => ({ ok: true, json: async () => data });

test('W2-C5 evidence URL encodes document, section and passes cancellation', async () => {
    const signal = new AbortController().signal;
    mockFetch.mockResolvedValueOnce(json(pageData()));
    await fetchWorkspaceEvidence({ ...request, doc_id: 'A+B', ver: 'V2', cid: 'C3', section: 'A & B', offset: 0 }, signal);
    const [url, init] = mockFetch.mock.calls[0];
    expect(url).toContain('/evidence/A%2BB?');
    expect(new URL(url).searchParams.get('section')).toBe('A & B');
    expect(init).toMatchObject({ signal, cache: 'no-store' });
});

test('W2-C5 mirrored mode, identity, pagination, outline and notice equivalence', () => {
    const data = pageData();
    expect(validWorkspaceEvidence(data, request)).toBe(true);
    for (const bad of [
        { doc: doc('b') }, { doc: { ...doc(), compile_id: null } }, { doc: { ...doc(), searchable: false } },
        { generation_id: null }, { original_present: null }, { summary: null }, { content_kind: 'original' },
        { total_chars: 20000001 }, { body_available: false }, { body_sha256: null }, { body_sha256: 'A'.repeat(64) },
        { offset: 1 }, { limit: 50000 }, { body_slice: 'x' }, { slice_chars: 999 }, { next_offset: 999 }, { has_more: false },
        { requested_ver_matched: true }, { requested_cid_matched: false }, { notices: [{ code: 'unexpected', doc_id: 'a' }] },
        { sections_truncated: true }, { sections: [section('a'), section('a')] }, { sections: [section('a', 1004)] },
        { sections: [section('x\n')] }, { section_ambiguous: true }, { matched_section: data.sections[0] },
    ]) expect(validWorkspaceEvidence({ ...data, ...bad }, request)).toBe(false);
    const mismatch = { ...data, requested_ver_matched: false, requested_cid_matched: false,
        notices: ['version_changed', 'compile_changed'].map(code => ({ code, doc_id: 'a' })) };
    const older = { ...request, ver: 'V1', cid: 'C1' };
    expect(validWorkspaceEvidence(mismatch, older)).toBe(true);
    expect(validWorkspaceEvidence({ ...mismatch, notices: mismatch.notices.slice(1) }, older)).toBe(false);
    const v1 = { ...data, library_mode: 'v1', generation_id: null, summary: null, original_present: null,
        doc: { ...doc(), doc_version_id: null, compile_id: null } };
    expect(validWorkspaceEvidence(v1, request)).toBe(true);
    expect(validWorkspaceEvidence({ ...v1, total_chars: 10485761 }, request)).toBe(false);
});

test('W2-C6 exact, numbered and unique substring matches use code points', () => {
    const rows = ['安全', '安 全', '1. 设备', '第二章 设备', '🚀港口', '🚀技术'].map((s, i) => section(s, i * 10));
    expect(matchEvidenceSection(rows, '安　全')).toEqual({ match: rows[0], ambiguous: true });
    expect(matchEvidenceSection(rows, '设备')).toEqual({ match: rows[2], ambiguous: true });
    expect(matchEvidenceSection(rows, '港口').match).toEqual(rows[4]);
    expect(matchEvidenceSection(rows, '🚀').match).toBeNull();
    expect(matchEvidenceSection([section('港口A'), section('港口B')], '港口')).toEqual({ match: null, ambiguous: true });
});

test('P2B-D02 numeric section with trailing space accepts the V1 evidence response', () => {
    const heading = section('第一章 1');
    const data: WorkspaceEvidenceData = {
        ...pageData(), library_mode: 'v1', generation_id: null, original_present: null,
        doc: { ...doc(), doc_version_id: null, compile_id: null }, summary: { trust: 'v1_compat', abstract: 'test' },
        total_chars: 7, limit: 10000, body_slice: '# 第一章 1', slice_chars: 7, has_more: false, next_offset: null,
        sections: [heading], matched_section: heading,
    };
    const req = { doc_id: 'a', section: '1 ' };
    expect({ ...matchEvidenceSection(data.sections, req.section), valid: validWorkspaceEvidence(data, req) })
        .toEqual({ match: heading, ambiguous: false, valid: true });
});

function drawer(req: WorkspaceEvidenceRequest = request) {
    const onClose = jest.fn(), observe = jest.fn();
    let seq = 0;
    render(<EvidenceDrawer request={req} issue={() => ++seq} observe={observe} onClose={onClose} />);
    return { onClose, observe };
}

test('W2-C7 half-open window jumps at exact end and Escape closes', async () => {
    const next = pageData('G3', 1000);
    next.matched_section = next.sections[0];
    mockFetch.mockResolvedValueOnce(json(pageData())).mockResolvedValueOnce(json(next));
    const { onClose } = drawer();
    fireEvent.click(await screen.findByText(/结论 · 1000/));
    expect(await screen.findByText(/窗口 \[1000, 1004\)/)).toBeVisible();
    expect(mockFetch.mock.calls[1][0]).toContain('offset=1000');
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
});

test('W2-C7 same document appends, changed generation restarts at zero', async () => {
    mockFetch.mockResolvedValueOnce(json(pageData())).mockResolvedValueOnce(json(pageData('G4', 1000)))
        .mockResolvedValueOnce(json(pageData('G4'))).mockResolvedValueOnce(json(pageData('G4', 1000)));
    const { observe } = drawer();
    fireEvent.click(await screen.findByText('加载更多正文'));
    expect(await screen.findByText(/内容已变化/)).toBeVisible();
    await waitFor(() => expect(observe).toHaveBeenCalledTimes(3));
    expect(mockFetch.mock.calls[2][0]).toContain('offset=0');
    fireEvent.click(screen.getByText('加载更多正文'));
    expect(await screen.findByText(/窗口 \[0, 1004\)/)).toBeVisible();
});

test('W2-C8 repeated names at zero, generation change while jumping twice ends in retry', async () => {
    const first = pageData();
    first.sections.unshift(section('结论'));
    const changed = (gen: string) => ({ ...first, generation_id: gen, section_ambiguous: true, matched_section: first.sections[0] });
    mockFetch.mockResolvedValueOnce(json(first)).mockResolvedValueOnce(json({
        ...pageData('G4', 1000), sections: first.sections, matched_section: first.sections[0], section_ambiguous: true,
    })).mockResolvedValueOnce(json(changed('G5')));
    drawer();
    fireEvent.click(await screen.findByText('结论 · 0'));
    expect(screen.getByText(/存在重名/)).toBeVisible();
    fireEvent.click(screen.getByText('结论 · 1000'));
    expect(await screen.findByText(/连续更新/)).toBeVisible();
    expect(screen.getByText('重试')).toBeVisible();
    expect(mockFetch).toHaveBeenCalledTimes(3);
});

test('W2-C9 real Markdown maps literal citations only, without HTML, links or code activation', () => {
    const open = jest.fn();
    const text = ['[1] [港口a · 章节] [2] \\[1] &#91;1] [1](https://example.test)',
        '![1](foo) \x60[1]\x60', '', '    [1]', '',
        '<button>伪造</button>', '', '[1][ref]', '', '[ref]: https://example.test'].join('\n');
    const { container } = render(<Answer text={text} sources={[doc()]} onEvidence={open} />);
    const buttons = screen.getAllByRole('button');
    expect(buttons.map(b => b.textContent)).toEqual(['[1]', '[港口a · 章节]']);
    expect(container.querySelector('a button, img, code button')).toBeNull();
    fireEvent.click(buttons[1]);
    expect(open).toHaveBeenCalledWith(doc(), '章节');
});

test('W2-C10 pending, duplicate-title and code-protected tables stay passive', () => {
    const text = ['\x60start', 'X | Y', '--- | ---', '[1] | b', 'end\x60', '',
        '    X | Y', '    --- | ---', '    a | b', '', '[港口a · 章节]'].join('\n');
    const open = jest.fn();
    const { rerender } = render(<Answer text={text} sources={[doc(), doc()]} onEvidence={open} />);
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByRole('table')).toBeNull();
    rerender(<Answer text="[1]" sources={[doc()]} pending onEvidence={open} />);
    expect(screen.queryByRole('button')).toBeNull();
});

test('W2-C11 real CommonMark definitions keep first multiline container target, title and double entity', () => {
    const text = ['> [ref]:', '>   <https://example.test/?a=&amp;copy;>', '>   "A &amp;copy; B"', '',
        '[link][ref]', '', '名称 | 地址', '--- | ---', '甲 | [link][ref]', '', '[ref]: https://wrong.test'].join('\n');
    const baseline = render(<Markdown>{text}</Markdown>);
    const first = baseline.container.querySelector('a')!;
    const values = [first.getAttribute('href'), first.getAttribute('title')];
    expect(values).toEqual(['https://example.test/?a=&copy;', 'A &copy; B']);
    baseline.unmount();
    render(<Answer text={text} />);
    const links = screen.getAllByRole('link');
    expect(links).toHaveLength(2);
    for (const a of links) expect([a.getAttribute('href'), a.getAttribute('title')]).toEqual(values);
});

test('W2-C12 definition-like text cannot interrupt a paragraph or bind across a table', () => {
    render(<Answer text={'正文\n[bad]: https://wrong.test\n\nA|B\n---|---\n[链接][bad]|乙'} />);
    expect(screen.queryByRole('link')).toBeNull();
});

const clean: WorkspaceComponent = {
    type: 'component', component: 'audit_status_card', trust: 'audit_store_projection',
    data: {
        summary: { run_id: 'a', run_status: 'completed', archived_run_status: 'completed', persisted: true,
            publish_confirmed: true, input_current: true, disk_state: 'confirmed', candidates_total: 2,
            candidates_checked: 2, judged_count: 2, failed_count: 0, pending_count: 0, total: 0, conflicts_count: 0,
            effective_conflicts_count: 0, last_updated: null, clean_verified: true },
        contradictions: [], effective_contradictions: [],
    },
};
const direct: WorkspaceTurnRequest = { query: '查看稽核状态', history: [], context: { mode_hint: 'direct' } };
function audit(seq = 10): DisplayTurn {
    return {
        origin: 'live', issuedSeq: seq, question: direct.query, context: { mode_hint: 'direct' },
        meta: { type: 'meta', protocol: 'workspace_stream_v1', turn_id: String(seq), library_mode: 'v2_active', generation_id: 'G3' },
        route: { type: 'route', level: 'L0', single_doc_focus: false, notices: [],
            resolved_context: { doc_id: null, term: null, has_explicit_compare: false, explicit_compare_valid_ids: [] } },
        text: '', source: { type: 'source', evidence_status: 'direct_tool', sources: [] }, components: [clean],
    };
}
function qualify(obs = newObservation(), seq = 10) {
    beginAuditObservation(obs, seq, direct);
    recordGenerationObservation(obs, seq, audit(seq).meta);
    finishAuditObservation(obs, seq, audit(seq));
    return obs;
}
const low = { ...audit().meta, generation_id: 'G2' };

test.each([[11, 12], [12, 11]])('W2-C15 ordinary responses %s then %s cannot hide a rollback', (a, b) => {
    const obs = qualify();
    expect(auditQualification(audit(), obs)).toBe('verified_clean');
    for (const i of [a, b]) recordGenerationObservation(obs, i, i === 11 ? low : audit().meta);
    expect(obs.max_v2_generation_num).toBe(BigInt(3));
    expect(obs.latest_observed_generation?.generation_id).toBe('G3');
    expect(obs.latest_invalidation_seq).toBe(11);
    expect(auditQualification(audit(), obs)).toBe('generation_changed');
    expect(reviewSheet([audit()], obs)).not.toContain('未发现冲突');
});

test('W2-C15 late rollback cannot invalidate a qualified newer recheck, G3 to V1 to G3 works', () => {
    const obs = qualify();
    qualify(obs, 12);
    recordGenerationObservation(obs, 11, low);
    expect(auditQualification(audit(12), obs)).toBe('verified_clean');
    recordGenerationObservation(obs, 13, { library_mode: 'v1', generation_id: null });
    expect(auditQualification(audit(12), obs)).toBe('generation_changed');
    qualify(obs, 14);
    expect(auditQualification(audit(14), obs)).toBe('verified_clean');
    expect(auditQualification(audit(12), obs)).toBe('superseded');
    expect(auditQualification({ ...audit(14), origin: 'restored' }, obs)).toBe('restored_history');
});

test('W2-C15 G3 to V1 to G2 blocks even a clean recheck until G3 returns', () => {
    const obs = qualify();
    recordGenerationObservation(obs, 11, { library_mode: 'v1', generation_id: null });
    const rollback = audit(12);
    rollback.meta.generation_id = 'G2';
    beginAuditObservation(obs, 12, direct);
    recordGenerationObservation(obs, 12, rollback.meta);
    finishAuditObservation(obs, 12, rollback);
    expect(obs.max_v2_generation_num).toBe(BigInt(3));
    expect(obs.latest_completed_audit_seq).toBe(10);
    expect(auditQualification(rollback, obs)).not.toBe('verified_clean');
    qualify(obs, 13);
    expect(auditQualification(audit(13), obs)).toBe('verified_clean');
});

test('W2-C16 direct with comparison pauses at launch, zero card and failed auto probes latch', () => {
    const obs = qualify();
    beginAuditObservation(obs, 11, { ...direct, context: { mode_hint: 'direct', compare_doc_ids: ['a'] } });
    expect(auditQualification(audit(), obs)).toBe('superseded');
    finishAuditObservation(obs, 11, { ...audit(11), components: [] });
    expect(obs.audit_invalidated).toBe(true);
    qualify(obs, 12);
    beginAuditObservation(obs, 13, { query: '分析冲突' });
    expect(auditQualification(audit(12), obs)).toBe('superseded');
    observeRoute(obs, 13, 'L2');
    expect(auditQualification(audit(12), obs)).toBe('verified_clean');
    beginAuditObservation(obs, 14, { query: '稽核' });
    finishAuditObservation(obs, 14);
    expect(obs.audit_invalidated).toBe(true);
    beginAuditObservation(obs, 15, { query: '稽核' });
    observeRoute(obs, 15, 'L0');
    expect(obs.latest_audit_issued_seq).toBe(15);
    const progress = jest.fn();
    const parser = createWorkspaceTurn(direct, progress);
    parser.push(audit().meta);
    parser.push(audit().route);
    expect(progress.mock.calls.map(([e]) => e.type)).toEqual(['meta', 'route']);
});

test('W2-C16 standalone clean card is not green without a current observation', () => {
    render(<ComponentCatalog item={clean} onFocus={jest.fn()} onCompare={jest.fn()} onTerm={jest.fn()} />);
    expect(screen.getByText(/历史记录/)).toBeVisible();
    expect(screen.queryByText(/未发现冲突/)).toBeNull();
});

function stored() {
    const t = audit();
    delete t.issuedSeq;
    return t;
}
const shortage = { code: 'compare_target_invalid_or_insufficient', doc_id: null };
test('W2-C19 auto L0 rejects compare_candidates_shortage and the protocol shortage notice', () => {
    const t = stored();
    t.context = { mode_hint: 'auto' };
    expect(t.route.level).toBe('L0');
    expect(validStoredTurn(t)).toBe(true);
    for (const code of ['compare_candidates_shortage', shortage.code]) {
        expect(validStoredTurn({ ...t, route: { ...t.route, notices: [{ code, doc_id: null }] } })).toBe(false);
    }
});

test('W2-C19 restored turn ignores forged origin and rejects extra fields or replay violations', () => {
    const t = stored();
    expect(validStoredTurn(t)).toBe(true);
    expect(t.origin).toBe('restored');
    expect(validStoredTurn({ ...stored(), issuedSeq: 10 })).toBe(false);
    expect(validStoredTurn({ ...stored(), meta: { ...t.meta, origin: 'live' } })).toBe(false);
    expect(validStoredTurn({ ...stored(), source: { ...t.source, body_slice: 'injected' } })).toBe(false);
    expect(validStoredTurn({ ...stored(), context: { mode_hint: 'direct', history: [] } })).toBe(false);
    expect(validStoredTurn({ ...stored(), components: [{ ...clean, trust: 'v1_compat' }] })).toBe(false);
    expect(validStoredTurn({ ...stored(), source: { ...t.source, sources: [doc()] } })).toBe(false);
    expect(validStoredTurn({ ...stored(), route: { ...t.route, notices: [shortage] } })).toBe(false);
    expect(toWorkspaceContext({ doc_id: 'a', doc_version_id: null, compile_id: null }, '', [], 'auto').compile_id).toBeUndefined();
});

test('W2-C19 qa body notice forbidden and unresolved, duplicate-role notices checked in both directions', () => {
    const t = stored();
    t.components = [];
    t.context = { mode_hint: 'qa', doc_id: 'a', compare_doc_ids: ['a'], compare_compile_ids: { a: 'C3' } };
    t.route.level = 'L1';
    t.source.evidence_status = 'no_candidates';
    t.route.resolved_context.has_explicit_compare = true;
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices = [{ code: 'doc_not_searchable', doc_id: 'a' }];
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices.push({ code: 'compile_changed', doc_id: 'a' });
    expect(validStoredTurn(t)).toBe(true);
    t.route.notices.push({ code: 'doc_missing', doc_id: 'a' });
    expect(validStoredTurn(t)).toBe(false);
    t.route.resolved_context.doc_id = 'a';
    t.route.resolved_context.explicit_compare_valid_ids = ['a'];
    t.route.notices = [{ code: 'focus_doc_body_unavailable', doc_id: 'a' }];
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices = [];
    t.context.mode_hint = 'compare';
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices = [shortage, { code: 'focus_doc_body_unavailable', doc_id: 'a' }];
    expect(validStoredTurn(t)).toBe(true);
});

function comparison() {
    const t = stored();
    t.context = { mode_hint: 'auto' };
    t.route.level = 'L2';
    t.text = 'test';
    t.source = { type: 'source', sources: [doc()], evidence_status: 'supported' };
    t.components = [{ type: 'component', component: 'doc_comparison_matrix', trust: 'snapshot_derived', data: {
        analysis_mode: 'metadata_only_single_evidence', included_refs: [doc()],
        docs: [{ ...doc(), analysis_inclusion: 'included' }, { ...doc('b'), analysis_inclusion: 'excluded' }],
    } }];
    return t;
}

test('W2-C19 automatic L2 matrix requires two documents and excludes shortage', () => {
    const t = comparison();
    expect(validStoredTurn(t)).toBe(true);
    t.route.notices = [shortage];
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices = [];
    const c = t.components[0];
    if (c.component === 'doc_comparison_matrix') c.data.docs.pop();
    expect(validStoredTurn(t)).toBe(false);
});

function thread(seq = 10) {
    return { ...newSession(), turns: [audit(seq)] };
}

test('W2-C20 exclusive lock surrounds read/merge/write/readback across tabs', async () => {
    let held = false, chain = Promise.resolve();
    const request = jest.fn((_name, _options, fn) => {
        const next = chain.then(async () => {
            expect(held).toBe(false);
            held = true;
            try { return await fn(); } finally { held = false; }
        });
        chain = next.then(() => undefined);
        return next;
    });
    const a = thread(), b = thread(11);
    Object.defineProperty(navigator, 'locks', { value: { request }, configurable: true });
    const set = Storage.prototype.setItem;
    jest.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, k, v) {
        expect(held).toBe(true);
        set.call(this, k, v);
    });
    const results = await Promise.all([saveSession(a), saveSession(b)]);
    expect(results.every(r => r.status === 'saved' && !r.bestEffort)).toBe(true);
    expect(loadSessions().sessions).toHaveLength(2);
    expect(loadSessions().sessions[0].turns[0].origin).toBe('restored');
    await Promise.all([deleteSession(a.id), saveSession(a)]);
    expect(loadSessions().sessions.map(s => s.id)).toEqual([b.id]);
    await clearSessions();
    expect(loadSessions().sessions).toHaveLength(0);
    expect(request).toHaveBeenCalledTimes(5);
    expect(request).toHaveBeenCalledWith(SESSION_KEY, { mode: 'exclusive' }, expect.any(Function));
});

test('W2-C21 fallback retries interleaved writer, at most three attempts', async () => {
    const a = thread(), b = thread(11);
    await saveSession(b);
    const other = localStorage.getItem(SESSION_KEY)!;
    const set = Storage.prototype.setItem;
    const mock = jest.spyOn(Storage.prototype, 'setItem').mockImplementationOnce(function (this: Storage, k) {
        set.call(this, k, other);
    });
    expect(await saveSession(a)).toMatchObject({ status: 'saved', bestEffort: true });
    expect(mock).toHaveBeenCalledTimes(2);
    expect(loadSessions().sessions).toHaveLength(2);
    mock.mockClear().mockImplementation(function (this: Storage, k) { set.call(this, k, other); });
    expect((await saveSession(a)).status).toBe('conflict');
    expect(mock).toHaveBeenCalledTimes(3);
});

test('W2-C22 independent tombstones, dormant revision, clear watermark and unsafe keys', async () => {
    jest.spyOn(Date, 'now').mockReturnValue(100);
    const a = thread();
    await saveSession(a);
    const saved = loadSessions().sessions[0];
    await deleteSession(a.id);
    for (let i = 0; i < 201; i++) await deleteSession('removed-' + i);
    expect(loadSessions().tombstones).toHaveLength(200);
    expect(loadSessions().tombstones).not.toContain(a.id);
    expect((await saveSession(saved)).status).toBe('deleted');
    await clearSessions();
    expect((await saveSession(a)).status).toBe('deleted');
    expect(newSession().created_at).toBe(101);
    expect((await saveSession({ ...thread(), id: '__proto__' })).status).toBe('invalid');
});

test('W2-C22 UTF-16 limits retain prior record, fail closed for oversize reads', async () => {
    await saveSession(thread());
    const prev = localStorage.getItem(SESSION_KEY);
    const big = thread();
    big.turns[0].text = '🚀'.repeat(375000);
    expect((await saveSession(big)).status).toBe('too_large');
    expect(localStorage.getItem(SESSION_KEY)).toEqual(prev);
    localStorage.setItem(SESSION_KEY, '🚀'.repeat(1000001));
    expect(loadSessions().error).toBe(true);
});

test('W2-C23 five fields merge roles but never infer a version from an entity edge', () => {
    const a = comparison(), b = stored();
    b.origin = 'restored';
    b.components = [{ type: 'component', component: 'entity_subgraph', trust: 'compiled_artifact', data: {
        term: '港', total_edges: 1, total_neighbors: 1, neighbors: ['口'], edges: [
            { doc_id: 'a', source: '港', target: '口', type: '关联', confidence: null, edge_origin: 'extracted_with_doc' },
        ],
    } }];
    const rows = reviewRows([a, b]);
    expect(rows).toHaveLength(3);
    expect(rows[0].roles).toEqual(['回答来源', '对比对象']);
    expect(rows[0].kinds).toEqual(['正文依据', '已纳入分析']);
    expect(rows[2]).toMatchObject({ doc_version_id: null, compile_id: null, turns: ['第 2 轮（本地恢复）'] });
    const sheet = reviewSheet([a, b], newObservation());
    expect(sheet.startsWith('# 评审依据单（草稿）')).toBe(true);
    expect(sheet).toContain('来源性质');
    expect(sheet).not.toMatch(/签认人|签字栏|body_slice/);
});

test('W2-C24 escaped inline, cells and blocks render no injected elements in real Markdown', () => {
    const attack = ['# 伪签', '---', '===', '    代码', '1) 列表', '2. 列表', '- 列表', '+ 列表',
        '> 引用', '<script>alert(1)</script>', '<https://example.test>', '[x](https://example.test)',
        '![image](foo)', '\x60a\x60 *b* **c** _d_ ~~e~~ |', '\\[y](z)', '    <button>ok</button>'].join('\n');
    const { container } = render(<Markdown>{sanitizeBlock(attack) + '\n\n' + sanitizeCell(attack)}</Markdown>);
    expect(container.querySelectorAll('h1,h2,h3,h4,h5,h6,a,button,script,img,em,strong,code,pre,ol,ul,hr,blockquote,del,table')).toHaveLength(0);
    expect(container).toHaveTextContent('伪签');
    const t = comparison();
    t.text = attack;
    t.question = attack;
    t.source.sources[0].title = attack;
    const { container: report } = render(<Markdown>{reviewSheet([t], newObservation())}</Markdown>);
    expect(report.querySelectorAll('h1')).toHaveLength(1);
    expect(report.querySelectorAll('a,button,script,img,code,pre,ol,ul,hr,blockquote')).toHaveLength(0);
    expect(sanitizeBlock('🚀'.repeat(4001))).toBe('🚀'.repeat(4000) + '…');
});

test('W2-C24 sanitizeBlock prevents pipe tables and injected markup through Answer', () => {
    const payload = ['a | b', '--- | ---', 'c | d', '', '# 伪签', '- 列表', '1) 序号', '',
        '> 引用', '', '[链接](https://example.test) ![图片](image.png) [1]', '<button>签认</button>'].join('\n');
    const props = { sources: [doc()], onEvidence: jest.fn() };
    const { container, rerender } = render(<Answer {...props} text={payload} />);
    expect(container.querySelector('table')).toBeInTheDocument();
    rerender(<Answer {...props} text={sanitizeBlock(payload)} />);
    expect(container).toHaveTextContent('a | b');
    expect(container.querySelectorAll('table,li,a,img,blockquote,button,h1,h2,h3,h4,h5,h6')).toHaveLength(0);
});

test('W2-C24 downloads have a bounded safe name and revoke the blob URL', () => {
    const old = { createObjectURL: URL.createObjectURL, revokeObjectURL: URL.revokeObjectURL };
    const revoke = jest.fn();
    Object.assign(URL, { createObjectURL: () => 'blob:test', revokeObjectURL: revoke });
    try {
        let file = '';
        jest.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
            file = this.download;
        });
        downloadReviewSheet('草稿', '../../CON:"一*');
        expect(file).toMatch(/^评审依据单-草稿-[a-zA-Z0-9_-]+\.md$/);
        expect(revoke).toHaveBeenCalledWith('blob:test');
    } finally { Object.assign(URL, old); }
});

function stream(t: DisplayTurn) {
    const frames = [t.meta, t.route, ...t.components, t.source, { type: 'done', completed: true }];
    const value = new TextEncoder().encode(frames.map(f => 'data: ' + JSON.stringify(f) + '\n\n').join(''));
    const read = jest.fn().mockResolvedValueOnce({ value, done: false }).mockResolvedValue({ done: true });
    return { ok: true, body: { getReader: () => ({ read, releaseLock: jest.fn() }) } };
}

test.each([
    ['新建会话', false],
    ['1 轮 · 另一线程稽核', false],
    ['1 轮 · 查看稽核状态', false],
    ['1 轮 · 查看稽核状态', true],
] as const)('P2B-D01 WorkspaceClient isolates delayed G9 after %s (ignore abort: %s)', async (name, ignoreAbort) => {
    const other = thread(30);
    other.turns[0].question = '另一线程稽核';
    await saveSession(other);
    let resolve!: (response: unknown) => void;
    mockFetch.mockResolvedValueOnce(stream(audit(20)))
        .mockImplementationOnce(() => new Promise(done => { resolve = done; }))
        .mockResolvedValueOnce(stream(audit(21)));
    render(<WorkspaceClient />);
    const check = () => screen.getByRole('button', { name: '查看稽核状态' }).click();
    await act(async () => check());
    expect(screen.getByText('已核实，未发现冲突')).toBeVisible();
    fireEvent.change(screen.getByLabelText('文档编号'), { target: { value: 'a' } });
    fireEvent.click(screen.getByText('聚焦文档'));
    fireEvent.click(screen.getByText('查看提取正文'));
    expect(screen.getByRole('dialog')).toBeVisible();
    const signal = mockFetch.mock.calls[1][1].signal as AbortSignal;
    const late = { ...pageData('G9'), limit: 10000, total_chars: 1000, sections: [], has_more: false, next_offset: null };
    expect(validWorkspaceEvidence(late, { doc_id: 'a' })).toBe(true);
    const target = screen.getByRole('button', { name });
    // Disable cancellation in one same-ID case to exercise the independent observation identity guard.
    const abort = jest.spyOn(AbortController.prototype, 'abort');
    if (ignoreAbort) abort.mockImplementation(() => {});
    let abortedOnClick = false;
    await act(async () => {
        target.click();
        abortedOnClick = signal.aborted;
        resolve(json(late));
    });
    abort.mockRestore();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText(/G9|历史轮次/)).toBeNull();
    expect(screen.queryByText('已核实，未发现冲突')).toBeNull();
    // A leaked G9 would permanently bar G3 from qualifying in the new observation.
    await act(async () => check());
    expect(screen.queryByText('已核实，未发现冲突')).toBeVisible();
    expect(screen.queryByText(/知识库代际变化/)).toBeNull();
    expect(abortedOnClick).toBe(!ignoreAbort);
});

test('W2-C26 restore cannot become green, recheck is isolated, new thread discards draft and panel', async () => {
    await saveSession(thread());
    mockFetch.mockResolvedValueOnce(stream(audit(20)));
    render(<WorkspaceClient />);
    fireEvent.click(screen.getByRole('button', { name: /1 轮 · 查看稽核状态/ }));
    expect(screen.getByText(/历史记录/)).toBeVisible();
    fireEvent.click(screen.getByText('重新查证稽核状态'));
    expect(await screen.findByText('已核实，未发现冲突')).toBeVisible();
    expect(JSON.parse(mockFetch.mock.calls[0][1].body)).toEqual(direct);
    fireEvent.click(screen.getByText('导出评审依据单'));
    expect(screen.getByText('下载 Markdown 草稿')).toBeVisible();
    fireEvent.change(screen.getByLabelText('查证问题'), { target: { value: '草稿' } });
    fireEvent.click(screen.getByText('新建会话'));
    expect(screen.queryByRole('article')).toBeNull();
    expect(screen.queryByText('下载 Markdown 草稿')).toBeNull();
    expect(screen.getByLabelText('查证问题')).toHaveValue('');
});

test('W2-C5 only legacy_error may lack V2 text and all downgrade notices are necessary', () => {
    const d = { ...pageData(), body_slice: '', body_available: false, body_sha256: null, summary: null,
        total_chars: 0, slice_chars: 0, next_offset: null, has_more: false, sections: [],
        doc: { ...doc(), status: 'legacy_error', compile_id: null, searchable: false },
        notices: ['doc_not_searchable', 'focus_doc_body_unavailable'].map(code => ({ code, doc_id: 'a' })) };
    expect(validWorkspaceEvidence(d, request)).toBe(true);
    expect(validWorkspaceEvidence({ ...d, doc: { ...d.doc, status: 'legacy_raw' } }, request)).toBe(false);
    expect(validWorkspaceEvidence({ ...d, notices: d.notices.slice(1) }, request)).toBe(false);
});

test('W2-C8 stale results from aborted drawer never enter observation or UI', async () => {
    let resolve!: (d: unknown) => void;
    mockFetch.mockImplementationOnce(() => new Promise(done => { resolve = done; }))
        .mockResolvedValueOnce(json({ ...pageData('G4'), doc: doc('b') }));
    const observe = jest.fn(), close = jest.fn(), issue = jest.fn().mockReturnValueOnce(1).mockReturnValueOnce(2);
    const ui = render(<EvidenceDrawer request={request} observe={observe} issue={issue} onClose={close} />);
    ui.rerender(<EvidenceDrawer request={{ ...request, doc_id: 'b' }} observe={observe} issue={issue} onClose={close} />);
    expect(await screen.findByText('港口b')).toBeVisible();
    expect(mockFetch.mock.calls[0][1].signal.aborted).toBe(true);
    await act(async () => resolve(json(pageData())));
    expect(screen.queryByText('港口a')).toBeNull();
    expect(observe.mock.calls.map(([seq]) => seq)).toEqual([2]);
});

test('W2-C15 a later observation bars the pending audit from becoming current', () => {
    const obs = qualify();
    beginAuditObservation(obs, 11, direct);
    recordGenerationObservation(obs, 11, audit().meta);
    recordGenerationObservation(obs, 12, low);
    finishAuditObservation(obs, 11, audit(11));
    expect(obs.latest_completed_audit_seq).toBe(10);
    expect(auditQualification(audit(11), obs)).not.toBe('verified_clean');
    qualify(obs, 13);
    expect(auditQualification(audit(13), obs)).toBe('verified_clean');
});

test('W2-C19 conflicting focus and comparison version pins require one aggregated notice', () => {
    const t = comparison();
    t.context = { mode_hint: 'compare', doc_id: 'a', doc_version_id: 'V1',
        compare_doc_ids: ['a', 'b'], compare_versions: { a: 'V2' } };
    t.route.resolved_context = { doc_id: 'a', has_explicit_compare: true, term: null, explicit_compare_valid_ids: ['a', 'b'] };
    expect(validStoredTurn(t)).toBe(false);
    t.route.notices = [{ doc_id: 'a', code: 'version_changed' }];
    expect(validStoredTurn(t)).toBe(true);
    t.route.notices.push({ doc_id: 'a', code: 'version_changed' });
    expect(validStoredTurn(t)).toBe(false);
});

test('W2-C21 concurrent appends to the same revision retain both tabs’ turns', async () => {
    await saveSession(thread());
    const old = loadSessions().sessions[0];
    await Promise.all([11, 12].map(i => saveSession({ ...old, turns: [...old.turns, audit(i)] })));
    expect(loadSessions().sessions[0].turns.map(t => t.meta.turn_id)).toEqual(['10', '11', '12']);
});

test('W2-C26 nonsearchable notice opens drawer, Escape retains conversation and draft, deletion sync clears both', async () => {
    const t = stored();
    t.context = { mode_hint: 'direct', doc_id: 'a' };
    t.route.notices = [{ code: 'doc_not_searchable', doc_id: 'a' }];
    t.components = [];
    await saveSession({ ...thread(), turns: [t] });
    render(<WorkspaceClient />);
    fireEvent.click(screen.getByRole('button', { name: /1 轮 · 查看稽核状态/ }));
    fireEvent.change(screen.getByLabelText('查证问题'), { target: { value: '草稿' } });
    const data = pageData();
    mockFetch.mockResolvedValueOnce(json({ ...data, limit: 10000, has_more: false, next_offset: null,
        total_chars: 1000, sections: [] }));
    fireEvent.click(within(screen.getByRole('article')).getByText('查看提取正文'));
    expect(await screen.findByText(/原件已留存/)).toBeVisible();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByLabelText('查证问题')).toHaveValue('草稿');
    expect(screen.getByRole('article')).toBeVisible();
    await clearSessions();
    act(() => { window.dispatchEvent(new StorageEvent('storage', { key: SESSION_KEY })); });
    expect(screen.queryByRole('article')).toBeNull();
    expect(screen.getByLabelText('查证问题')).toHaveValue('');
});
