import {
    API_BASE, ApiError, type WorkspaceAuditSummary, type WorkspaceDocument, type WorkspaceOverviewData,
    type WorkspaceEvidenceRequest, type WorkspaceEvidenceSection, type WorkspaceEvidenceData, type WorkspaceContext,
    type WorkspaceRef, type WorkspaceSourceItem, type WorkspaceTurnRequest,
} from './api';

export type Trust = 'snapshot_fact' | 'snapshot_derived' | 'compiled_artifact' | 'inferred_relation' |
    'audit_store_projection' | 'v1_compat' | 'llm_analysis';

interface Version {
    doc_version_id: string;
    title: string;
    source_type: string | null;
    char_count: number | null;
    ingested_at: string | null;
    compile_id: string | null;
    first_generation_id: string;
    is_current: boolean;
    original_present: boolean;
    approval_status: string;
}
interface Relation { type: string; confidence: number | null }
interface Related extends Relation { doc_id: string; title: string; relations: Relation[] }
interface Edge extends Relation { source: string; target: string }
interface EntityEdge extends Edge { doc_id: string | null; edge_origin: 'extracted_with_doc' | 'inferred' }
interface Conflict {
    doc_a: string;
    doc_b: string;
    conflict_point: string | null;
    reasoning_chain: string | null;
    confidence: number | null;
    detected_at: string | null;
}
interface Matrix {
    analysis_mode: 'full_comparison' | 'metadata_only_single_evidence';
    docs: Array<WorkspaceDocument & { analysis_inclusion: 'included' | 'excluded' }>;
    included_refs: WorkspaceRef[];
}
interface Payloads {
    doc_profile_card: { doc: WorkspaceDocument; related_docs: Related[]; relations: Edge[] };
    doc_version_timeline: { doc: WorkspaceDocument; versions: Version[] };
    ontology_term_card: { term: string; parent: string | null; definition: string | null; children: string[] };
    entity_subgraph: { term: string; neighbors: string[]; edges: EntityEdge[]; total_neighbors: number; total_edges: number };
    audit_status_card: { summary: WorkspaceAuditSummary; contradictions: Conflict[]; effective_contradictions: Conflict[] };
    doc_comparison_matrix: Matrix;
}
export type WorkspaceComponent = {
    [K in keyof Payloads]: { type: 'component'; component: K; trust: Trust; data: Payloads[K] }
}[keyof Payloads];

interface Meta {
    type: 'meta';
    protocol: 'workspace_stream_v1';
    turn_id: string;
    library_mode: 'v1' | 'v2_active';
    generation_id: string | null;
}
export interface Route {
    type: 'route';
    level: 'L0' | 'L1' | 'L2';
    single_doc_focus: boolean;
    resolved_context: {
        doc_id: string | null;
        term: string | null;
        has_explicit_compare: boolean;
        explicit_compare_valid_ids: string[];
    };
    notices: Array<{ code: string; doc_id: string | null }>;
}
interface Source {
    type: 'source';
    evidence_status: 'direct_tool' | 'supported' | 'insufficient_evidence' | 'empty_response' | 'no_candidates';
    sources: WorkspaceSourceItem[];
}
export interface WorkspaceResult {
    meta: Meta;
    route: Route;
    components: WorkspaceComponent[];
    text: string;
    source: Source;
}
export type Progress = Pick<Meta, 'type' | 'library_mode' | 'generation_id'> |
    Pick<Route, 'type' | 'level' | 'single_doc_focus'> |
    { type: 'thought'; step: number; message: string } | { type: 'delta'; text: string; trust: string };

type Obj = Record<string, unknown>;
const obj = (x: unknown): x is Obj => !!x && typeof x === 'object' && !Array.isArray(x);
const str = (x: unknown): x is string => typeof x === 'string';
const named = (x: unknown): x is string => str(x) && !!x.trim();
const docId = (x: unknown): x is string => named(x) && x === x.trim() && [...x].length <= 128 &&
    !/[/\\\x00-\x1f\x7f-\x9f]|\.\./.test(x);
const bool = (x: unknown) => typeof x === 'boolean';
const count = (x: unknown): x is number => typeof x === 'number' && Number.isSafeInteger(x) && x >= 0;
const nullable = (x: unknown, valid: (x: unknown) => boolean) => x === null || valid(x);
const one = (x: unknown, values: string[]) => str(x) && values.includes(x);
const version = (x: unknown) => str(x) && /^V[1-9]\d*$/.test(x);
const compile = (x: unknown) => str(x) && /^C[1-9]\d*$/.test(x);
const generation = (x: unknown) => str(x) && /^G[1-9]\d*$/.test(x);
const list = <T>(x: unknown, max: number, valid: (item: unknown) => item is T, min = 0): x is T[] =>
    Array.isArray(x) && x.length >= min && x.length <= max && x.every(valid);
const distinct = (ids: string[]) => ids.length === new Set(ids).size;
const equal = (a: string[], b: string[]) => a.length === b.length && a.every((id, i) => id === b[i]);
const ids = (refs: WorkspaceRef[]) => refs.map(r => r.doc_id);
const sameRefs = (a: WorkspaceRef[], b: WorkspaceRef[]) => a.length === b.length && a.every((r, i) =>
    r.doc_id === b[i].doc_id && r.doc_version_id === b[i].doc_version_id && r.compile_id === b[i].compile_id);
const auditStates = ['not_run', 'legacy_unverified', 'corrupt_report', 'no_candidates', 'failed', 'partial', 'completed'];
const noticeCodes = ['doc_missing', 'doc_not_searchable', 'version_changed', 'compile_changed',
    'compare_target_invalid_or_insufficient', 'focus_doc_body_unavailable'];

// Python sorts the graph by Unicode code point, including non-BMP terms.
function compareText(a: string, b: string) {
    const left = [...a], right = [...b];
    for (let i = 0; i < Math.min(left.length, right.length); i++) {
        const diff = left[i].codePointAt(0)! - right[i].codePointAt(0)!;
        if (diff) return diff;
    }
    return left.length - right.length;
}

function compareEdges(a: EntityEdge, b: EntityEdge) {
    return compareText(a.source, b.source) || compareText(a.target, b.target) ||
        compareText(a.type, b.type) || compareText(a.doc_id ?? '', b.doc_id ?? '');
}

export function validAudit(x: unknown): x is WorkspaceAuditSummary {
    return obj(x) && nullable(x.run_id, str) && one(x.run_status, auditStates) &&
        (x.archived_run_status === null || one(x.archived_run_status, auditStates)) &&
        ['persisted', 'publish_confirmed', 'input_current'].every(k => nullable(x[k], bool)) &&
        (x.disk_state === null || one(x.disk_state, ['unchanged', 'confirmed', 'replaced_unverified', 'unreadable'])) &&
        ['candidates_total', 'candidates_checked', 'judged_count', 'failed_count', 'pending_count', 'total',
            'conflicts_count', 'effective_conflicts_count'].every(k => nullable(x[k], count)) &&
        nullable(x.last_updated, str) && bool(x.clean_verified) &&
        (!x.clean_verified || (x.run_status === 'completed' && x.archived_run_status === 'completed' &&
            x.persisted === true && x.publish_confirmed === true && x.input_current === true &&
            x.disk_state === 'confirmed' && count(x.candidates_total) && x.candidates_total > 0 &&
            x.judged_count === x.candidates_total && x.failed_count === 0 && x.pending_count === 0 &&
            x.total === 0 && x.conflicts_count === 0 && x.effective_conflicts_count === 0));
}

const validMode = (x: Obj) => x.library_mode === 'v1' ? x.generation_id === null :
    x.library_mode === 'v2_active' && generation(x.generation_id);
const ref = (x: unknown): x is WorkspaceRef => obj(x) && docId(x.doc_id) &&
    nullable(x.doc_version_id, version) && nullable(x.compile_id, compile);
const source = (x: unknown): x is WorkspaceSourceItem => obj(x) && str(x.title) && ref(x);
const doc = (x: unknown): x is WorkspaceDocument => obj(x) && source(x) && bool(x.searchable) &&
    str(x.status) && nullable(x.ingested_at, str) && nullable(x.char_count, count) && nullable(x.source_type, str);
const bound = (r: WorkspaceRef, v2: boolean) => !v2 || (version(r.doc_version_id) && compile(r.compile_id));

function validStatusCounts(value: unknown, total: number, searchable: number, v2: boolean) {
    if (!obj(value) || !count(value.compiled) || !count(value.pending) || !count(value.error)) return false;
    const sum = value.compiled + value.pending + value.error;
    return v2 ? sum === total && value.compiled === searchable : sum <= total;
}

export function validOverview(x: unknown): x is WorkspaceOverviewData {
    return obj(x) && validMode(x) && one(x.service_mode, ['ready', 'recovery_required']) &&
        nullable(x.write_busy, bool) && count(x.total_docs) && count(x.searchable_doc_count) &&
        x.searchable_doc_count <= x.total_docs &&
        (!('status_counts' in x) || validStatusCounts(x.status_counts, x.total_docs, x.searchable_doc_count,
            x.library_mode === 'v2_active')) && validAudit(x.audit) && list(x.recent_docs, 6, doc) &&
        distinct(ids(x.recent_docs)) && x.recent_docs.every(d => !d.searchable || bound(d, x.library_mode === 'v2_active'));
}

const validVersion = (x: unknown): x is Version => obj(x) && version(x.doc_version_id) && str(x.title) &&
    nullable(x.source_type, str) && nullable(x.char_count, count) && nullable(x.ingested_at, str) &&
    nullable(x.compile_id, compile) && generation(x.first_generation_id) &&
    bool(x.is_current) && bool(x.original_present) && str(x.approval_status);
const relation = (x: unknown): x is Relation => obj(x) && named(x.type) && nullable(x.confidence, Number.isFinite);
const edge = (x: unknown): x is Edge => obj(x) && named(x.source) && named(x.target) && relation(x);
const related = (x: unknown): x is Related => obj(x) && docId(x.doc_id) && str(x.title) &&
    list(x.relations, 10, relation, 1) && relation(x);
const conflict = (x: unknown): x is Conflict => obj(x) && named(x.doc_a) && named(x.doc_b) &&
    nullable(x.conflict_point, str) && nullable(x.reasoning_chain, str) && nullable(x.detected_at, str) &&
    nullable(x.confidence, Number.isFinite);
const entityEdge = (x: unknown): x is EntityEdge => obj(x) && edge(x) && nullable(x.doc_id, docId) &&
    (x.edge_origin === 'inferred' || (x.edge_origin === 'extracted_with_doc' && docId(x.doc_id)));
const matrixDoc = (x: unknown): x is Matrix['docs'][number] => obj(x) &&
    one(x.analysis_inclusion, ['included', 'excluded']) && doc(x);

function validMatrix(data: Obj, v2: boolean): boolean {
    if (!list(data.docs, 4, matrixDoc, 1) || !list(data.included_refs, 4, ref, 1) ||
        !distinct(ids(data.docs)) || !data.docs.every(d => d.searchable && bound(d, v2))) return false;
    const included = data.docs.filter(d => d.analysis_inclusion === 'included');
    return sameRefs(included, data.included_refs) && (data.analysis_mode === 'full_comparison' ?
        included.length >= 2 : data.analysis_mode === 'metadata_only_single_evidence' && included.length === 1);
}

function validComponent(x: Obj, meta: Meta): x is Obj & WorkspaceComponent {
    const d = x.data;
    if (!obj(d)) return false;
    const v2 = meta.library_mode === 'v2_active';
    const trust = (...levels: Trust[]) => v2 ? one(x.trust, levels) : x.trust === 'v1_compat';
    switch (x.component) {
        case 'audit_status_card':
            return x.trust === 'audit_store_projection' && validAudit(d.summary) &&
                list(d.contradictions, 50, conflict) && list(d.effective_contradictions, 50, conflict) &&
                (!d.summary.clean_verified || (!d.contradictions.length && !d.effective_contradictions.length));
        case 'doc_profile_card': {
            const current = d.doc;
            return trust('snapshot_derived') && doc(current) && bound(current, v2) &&
                list(d.related_docs, 50, related) && distinct(d.related_docs.map(r => r.doc_id)) &&
                d.related_docs.every(r => r.doc_id !== current.doc_id) && list(d.relations, 60, edge);
        }
        case 'doc_version_timeline':
            return trust('snapshot_fact') && doc(d.doc) && bound(d.doc, v2) && list(d.versions, 50, validVersion);
        case 'ontology_term_card':
            return trust('compiled_artifact') && named(d.term) && nullable(d.parent, str) &&
                nullable(d.definition, str) && list(d.children, 40, named);
        case 'entity_subgraph': {
            if (!named(d.term) || !list(d.neighbors, 40, named) || !distinct(d.neighbors) ||
                d.neighbors.includes(d.term) || !list(d.edges, 60, entityEdge) ||
                !count(d.total_neighbors) || d.total_neighbors < d.neighbors.length ||
                !count(d.total_edges) || d.total_edges < d.edges.length) return false;
            const endpoints = new Set([d.term, ...d.neighbors]);
            return d.neighbors.every((term, i, rows) => !i || compareText(rows[i - 1], term) < 0) &&
                d.edges.every((e, i, rows) => endpoints.has(e.source) && endpoints.has(e.target) &&
                    (!i || compareEdges(rows[i - 1], e) <= 0)) &&
                (d.edges.some(e => e.edge_origin === 'inferred' || !e.doc_id) ?
                    trust('inferred_relation') : trust('compiled_artifact', 'snapshot_derived'));
        }
        case 'doc_comparison_matrix':
            return trust('snapshot_derived') && validMatrix(d, v2);
        default:
            return false;
    }
}

function originalRequest(req: WorkspaceTurnRequest) {
    const ctx = req.context ?? {};
    const origCompareIds = [...new Set(ctx.compare_doc_ids ?? [])];
    return Object.freeze({
        hasExplicitCompare: !!origCompareIds.length, origCompareIds: Object.freeze(origCompareIds),
        origCompareVersions: Object.freeze({ ...ctx.compare_versions }),
        origCompareCompileIds: Object.freeze({ ...ctx.compare_compile_ids }),
        origDocId: ctx.doc_id, origDocVersionId: ctx.doc_version_id, origCompileId: ctx.compile_id,
        mode: ctx.mode_hint ?? 'auto', term: ctx.term?.trim(),
    });
}
type Original = ReturnType<typeof originalRequest>;

function validRoute(x: Obj, orig: Original): x is Obj & Route {
    const c = x.resolved_context;
    if (!one(x.level, ['L0', 'L1', 'L2']) || !bool(x.single_doc_focus) || !obj(c) ||
        !nullable(c.doc_id, docId) || (c.doc_id !== null && c.doc_id !== orig.origDocId) ||
        !nullable(c.term, named) || c.term !== (orig.term || null) ||
        c.has_explicit_compare !== orig.hasExplicitCompare || !list(c.explicit_compare_valid_ids, 4, docId) ||
        !Array.isArray(x.notices) || !x.notices.every(n => obj(n) && one(n.code, noticeCodes) &&
            (n.code === 'compare_target_invalid_or_insufficient' ? n.doc_id === null :
                docId(n.doc_id) && (n.doc_id === orig.origDocId || orig.origCompareIds.includes(n.doc_id))))) return false;
    const valid = c.explicit_compare_valid_ids;
    if (!equal(valid, orig.origCompareIds.filter(id => valid.includes(id))) ||
        (x.single_doc_focus && (!c.doc_id || x.level !== 'L1' || orig.hasExplicitCompare || orig.mode !== 'auto'))) return false;
    if (orig.mode === 'direct') return x.level === 'L0';
    if (orig.mode === 'qa') return x.level === 'L1';
    if (orig.hasExplicitCompare) return x.level === (valid.length === 1 ? 'L1' : 'L2');
    return orig.mode !== 'compare' || x.level !== 'L0';
}

function matchesRequest(r: WorkspaceRef, orig: Original, route: Route) {
    const id = r.doc_id;
    const changed = (code: string) => route.notices.some(n => n.code === code && n.doc_id === id);
    const requestedVersion = Object.hasOwn(orig.origCompareVersions, id) ? orig.origCompareVersions[id] : undefined;
    const requestedCompile = Object.hasOwn(orig.origCompareCompileIds, id) ? orig.origCompareCompileIds[id] : undefined;
    return ([requestedVersion, id === orig.origDocId && orig.origDocVersionId]
        .every(v => !v || v === r.doc_version_id || changed('version_changed')) &&
        [requestedCompile, id === orig.origDocId && orig.origCompileId]
            .every(v => !v || v === r.compile_id || changed('compile_changed')));
}

function validSource(x: Obj, meta: Meta, route: Route, orig: Original, matrix?: Matrix): x is Obj & Source {
    const status = x.evidence_status;
    const refs = x.sources;
    if (!list(refs, 5, source) || !distinct(ids(refs)) ||
        !refs.every(r => bound(r, meta.library_mode === 'v2_active') && matchesRequest(r, orig, route))) return false;
    if (route.level === 'L0') return status === 'direct_tool' && refs.length === 0;
    if (one(status, ['empty_response', 'no_candidates'])) return !refs.length && !matrix;
    if (!one(status, ['supported', 'insufficient_evidence']) || !refs.length) return false;
    const valid = route.resolved_context.explicit_compare_valid_ids;
    if (route.level === 'L2') {
        return !!matrix && sameRefs(refs, matrix.included_refs) &&
            (!orig.hasExplicitCompare || equal(ids(matrix.docs), valid));
    }
    if (route.single_doc_focus && (refs.length !== 1 || refs[0].doc_id !== route.resolved_context.doc_id)) return false;
    return orig.mode === 'qa' || !orig.hasExplicitCompare || valid.length !== 1 || equal(ids(refs), valid);
}

/** Stage each frame privately. Only a complete, consistent stream may enter conversation history. */
export function createWorkspaceTurn(request: WorkspaceTurnRequest, progress?: (event: Progress) => void) {
    const origReq = originalRequest(request);
    let meta: Meta | undefined, route: Route | undefined, sourceFrame: Source | undefined;
    let matrix: Matrix | undefined;
    let thoughtCount = 0;
    const components: WorkspaceComponent[] = [];
    let invalidated = false, errored = false, done = false, text = '';

    function accept(x: unknown): boolean {
        if (!obj(x) || done || errored) return false;
        if (!meta) {
            if (x.type !== 'meta' || x.protocol !== 'workspace_stream_v1' || !named(x.turn_id) ||
                x.turn_id.length > 64 || !validMode(x)) return false;
            meta = x as unknown as Meta;
            progress?.({ type: 'meta', library_mode: meta.library_mode, generation_id: meta.generation_id });
            return true;
        }
        if (x.type === 'error') {
            errored = true;
            return true;
        }
        if (x.type === 'thought') {
            if (sourceFrame || thoughtCount >= 20 || !count(x.step) || x.step < 1 ||
                !named(x.message) || [...x.message].length > 200) return false;
            thoughtCount++;
            progress?.({ type: 'thought', step: x.step, message: x.message });
            return true;
        }
        if (!route) {
            if (x.type !== 'route' || !validRoute(x, origReq)) return false;
            route = x;
            progress?.({ type: 'route', level: x.level, single_doc_focus: x.single_doc_focus });
            return true;
        }
        if (x.type === 'done') {
            done = x.completed === true && !!sourceFrame;
            return done;
        }
        if (sourceFrame) return false;
        switch (x.type) {
            case 'delta':
                if (!str(x.text) || !str(x.trust) || x.trust !== (route.level === 'L0' ? 'direct_tool' : 'llm_analysis')) return false;
                text += x.text;
                progress?.({ type: 'delta', text: x.text, trust: x.trust });
                return true;
            case 'component':
                if (!validComponent(x, meta) || components.some(c => c.component === x.component)) return false;
                if (x.component === 'doc_comparison_matrix') {
                    if (route.level !== 'L2' || matrix ||
                        !x.data.docs.every(d => matchesRequest(d, origReq, route!))) return false;
                    matrix = x.data;
                } else {
                    if (route.level !== 'L0') return false;
                    if ('doc' in x.data && (x.data.doc.doc_id !== route.resolved_context.doc_id ||
                        !matchesRequest(x.data.doc, origReq, route))) return false;
                    if ('term' in x.data && origReq.term && origReq.term !== x.data.term) return false;
                }
                components.push(x);
                return true;
            case 'source':
                if (!validSource(x, meta, route, origReq, matrix)) return false;
                sourceFrame = x;
                return true;
            default:
                return false;
        }
    }

    return {
        push(frame: unknown) {
            if (!invalidated && !accept(frame)) invalidated = true;
        },
        finish(): WorkspaceResult | null {
            return done && !invalidated && !errored && meta && route && sourceFrame ?
                { meta, route, source: sourceFrame, components, text } : null;
        },
    };
}

export async function streamWorkspaceTurn(request: WorkspaceTurnRequest, signal: AbortSignal,
                                          progress?: (event: Progress) => void): Promise<WorkspaceResult> {
    if (signal.aborted) throw new DOMException('已停止', 'AbortError');
    const turn = createWorkspaceTurn(request, progress);
    const response = await fetch(`${API_BASE}/api/v1/workspace/turn`, {
        method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream', 'X-Workspace-Progress': '1' },
        body: JSON.stringify(request), signal, cache: 'no-store',
    });
    if (!response.ok || !response.body) throw new ApiError('工作台请求未完成', response.status);
    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8', { fatal: true });
    let buffer = '';
    function consume(line: string) {
        if (!line.trim() || line.startsWith(':')) return;
        if (!line.startsWith('data:')) return turn.push(null);
        turn.push(JSON.parse(line.slice(5)));
    }
    const stop = () => { void reader.cancel().catch(() => undefined); };
    signal.addEventListener('abort', stop);
    try {
        if (signal.aborted) stop();
        while (!signal.aborted) {
            const { value, done } = await reader.read();
            if (signal.aborted) break;
            buffer += decoder.decode(value, { stream: !done });
            const lines = buffer.split(/\r?\n/);
            buffer = lines.pop() ?? '';
            for (const line of lines) consume(line);
            if (done) {
                consume(buffer);
                break;
            }
        }
        if (signal.aborted) throw new DOMException('已停止', 'AbortError');
        const result = turn.finish();
        if (!result) throw new Error('工作台响应未通过校验');
        return result;
    } catch (error) {
        if (!signal.aborted) stop();
        throw error;
    } finally {
        signal.removeEventListener('abort', stop);
        reader.releaseLock();
    }
}

const space = /[ \t\r\n\f\v\u00a0\u3000]+/g;
const numberPrefix = /^(?:第[零〇一二三四五六七八九十百千万两0-9]+[章节篇条部分卷]|[（(][一二三四五六七八九十百0-9]+[）)]|[一二三四五六七八九十百]+[、.．)]|[0-9]+(?:\.[0-9]+)*(?:[、.．)]|[ \t\u3000]+)|[0-9]+(?:\.[0-9]+)+)/;
const norm = (s: string) => s.replace(space, '').toLowerCase();
const stripNum = (s: string) => norm(s.replace(space, ' ').trim().replace(numberPrefix, ''));

export function matchEvidenceSection(rows: WorkspaceEvidenceSection[], query = '') {
    const full = norm(query);
    for (const key of [norm, stripNum]) {
        const target = key(query);
        const hits = rows.filter(row => target && key(row.title) === target);
        if (hits.length) return { match: hits[0], ambiguous: hits.length > 1 };
    }
    const hits = [...full].length >= 2 ? rows.filter(row => norm(row.title).includes(full)) : [];
    return { match: hits.length === 1 ? hits[0] : null, ambiguous: hits.length > 1 };
}

export function validWorkspaceEvidence(x: unknown, expectedReq: WorkspaceEvidenceRequest): x is WorkspaceEvidenceData {
    if (/[<>:"*?|]|\.$/.test(expectedReq.doc_id) || /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$/i.test(expectedReq.doc_id) ||
        (expectedReq.ver !== undefined && (!version(expectedReq.ver) || expectedReq.ver.length > 16)) ||
        (expectedReq.cid !== undefined && (!compile(expectedReq.cid) || expectedReq.cid.length > 16)) ||
        (expectedReq.section !== undefined && (!named(expectedReq.section) || [...expectedReq.section].length > 120 ||
            /[\x00-\x1f\x7f]/.test(expectedReq.section))) ||
        !obj(x) || !validMode(x) || !doc(x.doc) || x.doc.doc_id !== expectedReq.doc_id ||
        x.content_kind !== 'extracted_text' || !count(x.total_chars) || !bool(x.body_available) ||
        x.body_available !== (x.body_sha256 !== null) ||
        (x.body_sha256 !== null && (!str(x.body_sha256) || !/^[a-f0-9]{64}$/.test(x.body_sha256))) ||
        (!x.body_available && x.total_chars !== 0)) return false;
    const d = x.doc, total = x.total_chars, v2 = x.library_mode === 'v2_active';
    if (x.summary !== null && (!obj(x.summary) || !str(x.summary.abstract) ||
        x.summary.trust !== (v2 ? 'compiled_artifact' : 'v1_compat'))) return false;
    if (v2) {
        if (!version(d.doc_version_id) || !bool(x.original_present) || total > 20_000_000 ||
            !one(d.status, ['compiled', 'legacy_raw', 'legacy_error']) || d.searchable !== (d.status === 'compiled') ||
            (d.searchable ? !compile(d.compile_id) || !x.summary : d.compile_id !== null || x.summary !== null) ||
            (!x.body_available && d.status !== 'legacy_error')) return false;
    } else if (d.doc_version_id !== null || d.compile_id !== null || x.original_present !== null ||
        total > 10_485_760 || one(d.status, ['deleted', 'legacy_raw', 'legacy_error'])) return false;

    const vm = expectedReq.ver === undefined ? null : expectedReq.ver === d.doc_version_id;
    const cm = expectedReq.cid === undefined ? null : expectedReq.cid === d.compile_id;
    const required = [vm === false && 'version_changed', cm === false && 'compile_changed',
        !d.searchable && 'doc_not_searchable', !x.body_available && 'focus_doc_body_unavailable'].filter(str);
    if (x.requested_ver_matched !== vm || x.requested_cid_matched !== cm ||
        !Array.isArray(x.notices) || x.notices.length !== required.length ||
        !x.notices.every(n => obj(n) && n.doc_id === d.doc_id && one(n.code, required)) ||
        !distinct(x.notices.map(n => n.code))) return false;

    const section = (s: unknown): s is WorkspaceEvidenceSection => obj(s) && named(s.title) &&
        [...s.title].length <= 120 && !/[\x00-\x1f\x7f-\x9f]/.test(s.title) &&
        count(s.char_start) && count(s.char_end) && s.char_start + [...s.title].length <= s.char_end && s.char_end <= total;
    if (!list(x.sections, 200, section) || !bool(x.sections_truncated) ||
        (x.sections_truncated && x.sections.length !== 200) ||
        !x.sections.every((s, i, rows) => !i || s.char_start > rows[i - 1].char_end)) return false;
    const { match, ambiguous } = matchEvidenceSection(x.sections, expectedReq.section);
    const marked = x.matched_section;
    if (x.section_ambiguous !== ambiguous || (match ? !section(marked) || marked.title !== match.title ||
        marked.char_start !== match.char_start || marked.char_end !== match.char_end : marked !== null)) return false;

    const start = expectedReq.offset ?? match?.char_start ?? 0, limit = expectedReq.limit ?? 10000;
    const expSliceChars = Math.max(0, Math.min(total - start, limit));
    const expHasMore = start + expSliceChars < total;
    const expNextOffset = expHasMore ? start + expSliceChars : null;
    return count(start) && start <= 20_000_000 && count(limit) && limit >= 1000 && limit <= 50000 &&
        x.offset === start && x.limit === limit && x.slice_chars === expSliceChars &&
        str(x.body_slice) && [...x.body_slice].length === expSliceChars &&
        x.has_more === expHasMore && x.next_offset === expNextOffset;
}

type Generation = Pick<Meta, 'library_mode' | 'generation_id'>;
export function newObservation() {
    return {
        latest_generation_seq: 0, latest_observed_generation: null as Generation | null,
        max_v2_generation_num: BigInt(0), latest_invalidation_seq: 0, generation_changed_after_audit: false,
        latest_audit_issued_seq: 0, pending_audit_probe_seq: 0, latest_completed_audit_seq: 0,
        audit_invalidated: false,
    };
}
export type AuditObservation = ReturnType<typeof newObservation>;
const genNum = (gen: Generation) => BigInt(gen.generation_id?.slice(1) ?? '0');
const sameGen = (a: Generation | null, b: Generation) =>
    a?.library_mode === b.library_mode && a.generation_id === b.generation_id;

function latchGenerationInvalidation(obs: AuditObservation, seq: number) {
    obs.generation_changed_after_audit = true;
    obs.latest_invalidation_seq = Math.max(obs.latest_invalidation_seq, seq);
}

export function recordGenerationObservation(obs: AuditObservation, issuedSeq: number, gen: Generation) {
    const num = genNum(gen);
    if (gen.library_mode === 'v2_active' && num < obs.max_v2_generation_num) {
        // A newer ordinary turn cannot hide an older, post-audit rollback.
        if (issuedSeq > obs.latest_completed_audit_seq) latchGenerationInvalidation(obs, issuedSeq);
        return;
    }
    const higher = num > obs.max_v2_generation_num;
    if (higher) obs.max_v2_generation_num = num;
    if (!sameGen(obs.latest_observed_generation, gen) &&
        (higher || issuedSeq > obs.latest_completed_audit_seq)) latchGenerationInvalidation(obs, issuedSeq);
    if (issuedSeq >= obs.latest_generation_seq) {
        obs.latest_generation_seq = issuedSeq;
        obs.latest_observed_generation = { library_mode: gen.library_mode, generation_id: gen.generation_id };
    }
}

export function beginAuditObservation(obs: AuditObservation, seq: number, req: WorkspaceTurnRequest) {
    const mode = req.context?.mode_hint ?? 'auto';
    if (!/稽核|一致性|冲突|矛盾/.test(req.query)) return;
    if (mode === 'direct') obs.latest_audit_issued_seq = seq;
    if (mode === 'auto' && !req.context?.compare_doc_ids?.length) obs.pending_audit_probe_seq = seq;
}

export function observeRoute(obs: AuditObservation, seq: number, level: Route['level']) {
    if (seq !== obs.pending_audit_probe_seq) return;
    obs.pending_audit_probe_seq = 0;
    if (level === 'L0') obs.latest_audit_issued_seq = Math.max(seq, obs.latest_audit_issued_seq);
}

export function finishAuditObservation(obs: AuditObservation, seq: number, result?: WorkspaceResult) {
    if (obs.pending_audit_probe_seq === seq) {
        obs.pending_audit_probe_seq = 0;
        obs.latest_audit_issued_seq = Math.max(seq, obs.latest_audit_issued_seq);
    }
    if (seq !== obs.latest_audit_issued_seq) return;
    const card = result?.components.find(c => c.component === 'audit_status_card');
    if (!result || !card || !validComponent({ ...card }, result.meta) || result.route.level !== 'L0' ||
        seq < obs.latest_generation_seq || seq < obs.latest_invalidation_seq ||
        !sameGen(obs.latest_observed_generation, result.meta) || genNum(result.meta) < obs.max_v2_generation_num) {
        obs.audit_invalidated = true;
        return;
    }
    obs.latest_completed_audit_seq = seq;
    obs.audit_invalidated = false;
    obs.generation_changed_after_audit = false;
}

export type AuditQualification = 'verified_clean' | 'unverified' | 'restored_history' | 'generation_changed' | 'superseded';
export const auditLabels: Record<AuditQualification, string> = {
    verified_clean: '已核实，未发现冲突', unverified: '尚不能确认无冲突', restored_history: '历史记录，需重新查证',
    generation_changed: '知识库代际变化，需重新查证', superseded: '本次稽核已失效或正在重验',
};

export type StoredTurn = WorkspaceResult & { question: string; context: WorkspaceContext };
export type DisplayTurn = StoredTurn & { origin: 'live' | 'restored'; issuedSeq?: number };

export function auditQualification(turn: DisplayTurn, obs: AuditObservation): AuditQualification {
    if (turn.origin !== 'live' || !turn.issuedSeq) return 'restored_history';
    if (obs.generation_changed_after_audit || !sameGen(obs.latest_observed_generation, turn.meta)) return 'generation_changed';
    if (obs.audit_invalidated || obs.pending_audit_probe_seq || turn.issuedSeq !== obs.latest_audit_issued_seq ||
        turn.issuedSeq !== obs.latest_completed_audit_seq) return 'superseded';
    const card = turn.components.find(c => c.component === 'audit_status_card');
    return card && validComponent({ ...card }, turn.meta) && card.data.summary.clean_verified ? 'verified_clean' : 'unverified';
}

export function toWorkspaceContext(focus: WorkspaceRef | null, term: string, compare: WorkspaceRef[],
                                   mode: WorkspaceContext['mode_hint']): WorkspaceContext {
    return {
        mode_hint: mode, doc_id: focus?.doc_id, doc_version_id: focus?.doc_version_id ?? undefined,
        compile_id: focus?.compile_id ?? undefined, term: term.trim() || undefined,
        compare_doc_ids: compare.map(d => d.doc_id),
        compare_versions: Object.fromEntries(compare.filter(d => d.doc_version_id).map(d => [d.doc_id, d.doc_version_id!])),
        compare_compile_ids: Object.fromEntries(compare.filter(d => d.compile_id).map(d => [d.doc_id, d.compile_id!])),
    };
}

function validContext(c: unknown): c is WorkspaceContext {
    if (!obj(c) || !Object.keys(c).every(k => ['mode_hint', 'doc_id', 'doc_version_id', 'compile_id', 'term',
        'compare_doc_ids', 'compare_versions', 'compare_compile_ids'].includes(k))) return false;
    const ids = c.compare_doc_ids ?? [];
    if (!list(ids, 4, docId) || !distinct(ids) || c.compare_doc_ids === null) return false;
    const map = (x: unknown, valid: (v: unknown) => boolean) => x === undefined ||
        (obj(x) && Object.keys(x).every(id => ids.includes(id) && Object.hasOwn(x, id) && valid(x[id])));
    return (c.mode_hint === undefined || one(c.mode_hint, ['auto', 'direct', 'qa', 'compare'])) &&
        (c.doc_id === undefined || docId(c.doc_id)) &&
        (c.term === undefined || (str(c.term) && [...c.term].length <= 120)) &&
        (c.doc_version_id === undefined || (!!c.doc_id && version(c.doc_version_id))) &&
        (c.compile_id === undefined || (!!c.doc_id && compile(c.compile_id))) &&
        map(c.compare_versions, version) && map(c.compare_compile_ids, compile);
}

// Mirror _resolve for all roles of a document together. A notice may serve both roles.
function validResolution(turn: StoredTurn) {
    const { route, context: ctx, components, source, meta } = turn;
    const { notices, resolved_context: resolved, level } = route;
    const has = (code: string, id: string | null = null) => notices.some(n => n.code === code && n.doc_id === id);
    if (!distinct(notices.map(n => JSON.stringify([n.code, n.doc_id])))) return false;
    const ids = resolved.explicit_compare_valid_ids, explicit = resolved.has_explicit_compare;
    const mode = ctx.mode_hint ?? 'auto';
    const shortage = has('compare_target_invalid_or_insufficient');
    const matrix = components.find(c => c.component === 'doc_comparison_matrix');
    if (level === 'L0' || mode === 'qa' || mode === 'direct') {
        if (shortage) return false;
    } else if (explicit) {
        if (shortage !== (ids.length < 2)) return false;
    } else {
        if (matrix && (matrix.data.docs.length < 2 || shortage)) return false;
        if (mode === 'compare' && level === 'L1' && !shortage) return false;
        if (shortage && (route.single_doc_focus || (level === 'L2' && source.evidence_status !== 'no_candidates') ||
            source.sources.length > 1)) return false;
    }
    const docs: WorkspaceRef[] = [...source.sources, ...(matrix?.data.docs ?? [])];
    for (const c of components) {
        if ('doc' in c.data) {
            if (!c.data.doc.searchable) return false;
            docs.push(c.data.doc);
        }
    }
    const own = (m: Record<string, string> | undefined, id: string) => m && Object.hasOwn(m, id) ? m[id] : undefined;
    const candidates = new Set([...(ctx.compare_doc_ids ?? []), ...(ctx.doc_id ? [ctx.doc_id] : [])]);
    for (const id of candidates) {
        const focus = id === ctx.doc_id, compared = ctx.compare_doc_ids?.includes(id);
        const missing = has('doc_missing', id), unavailable = has('doc_not_searchable', id);
        const valid = !missing && !unavailable;
        const known = docs.filter(d => d.doc_id === id);
        if ((missing && unavailable) || (focus && valid !== (resolved.doc_id === id)) ||
            (compared && valid !== ids.includes(id)) || (!valid && known.length) ||
            (focus && !valid && level === 'L0' && components.length)) return false;
        if (has('focus_doc_body_unavailable', id) && (!valid || mode === 'qa' || level !== 'L1' ||
            source.evidence_status !== 'no_candidates' ||
            !(route.single_doc_focus ? focus : explicit && ids.length === 1 && ids[0] === id))) return false;
        if (level === 'L1' && mode !== 'qa' && (route.single_doc_focus && focus ||
            explicit && ids.length === 1 && ids[0] === id) && source.evidence_status === 'no_candidates' &&
            !has('focus_doc_body_unavailable', id)) return false;
        for (const key of ['doc_version_id', 'compile_id'] as const) {
            const isVersion = key === 'doc_version_id';
            const requested = [focus ? ctx[key] : undefined, own(isVersion ? ctx.compare_versions : ctx.compare_compile_ids, id)].filter(str);
            const changed = has(isVersion ? 'version_changed' : 'compile_changed', id);
            if (missing || !requested.length) {
                if (changed) return false;
                continue;
            }
            if (meta.library_mode === 'v1' || (unavailable && !isVersion)) {
                if (!changed) return false;
            } else if (known.length) {
                if (known.some(d => requested.some(v => v !== d[key]) !== changed)) return false;
            } else if (new Set(requested).size > 1 && !changed) return false;
        }
    }
    return true;
}

function shape(value: unknown, keys: string[]): value is Obj {
    return obj(value) && Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k));
}

export function validStoredTurn(x: unknown): x is DisplayTurn {
    if (!obj(x) || ![Object.prototype, null].includes(Object.getPrototypeOf(x))) return false;
    const keys = ['question', 'context', 'meta', 'route', 'components', 'text', 'source'];
    if (!keys.every(k => Object.hasOwn(x, k)) || !Object.keys(x).every(k => k === 'origin' || keys.includes(k)) ||
        !named(x.question) || [...x.question].length > 4000 || !validContext(x.context) || !str(x.text) ||
        !shape(x.meta, ['type', 'protocol', 'turn_id', 'library_mode', 'generation_id']) || x.meta.type !== 'meta' ||
        !shape(x.route, ['type', 'level', 'single_doc_focus', 'resolved_context', 'notices']) || x.route.type !== 'route' ||
        !shape(x.route.resolved_context, ['doc_id', 'term', 'has_explicit_compare', 'explicit_compare_valid_ids']) ||
        !Array.isArray(x.route.notices) || !x.route.notices.every(n => shape(n, ['code', 'doc_id'])) ||
        !shape(x.source, ['type', 'sources', 'evidence_status']) || x.source.type !== 'source' ||
        !Array.isArray(x.components) || x.components.length > 1 ||
        !x.components.every(c => shape(c, ['type', 'component', 'data', 'trust']) && c.type === 'component')) return false;
    const replay = createWorkspaceTurn({ query: x.question, context: x.context });
    replay.push(x.meta);
    replay.push(x.route);
    for (const item of x.components) replay.push(item);
    if (x.text) replay.push({ type: 'delta', text: x.text, trust: x.route.level === 'L0' ? 'direct_tool' : 'llm_analysis' });
    replay.push(x.source);
    replay.push({ type: 'done', completed: true });
    const result = replay.finish();
    if (!result || !validResolution({ ...result, question: x.question, context: x.context })) return false;
    x.origin = 'restored';
    return true;
}
