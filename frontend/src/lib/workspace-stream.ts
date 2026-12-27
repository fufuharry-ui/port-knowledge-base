import {
    API_BASE, ApiError, type WorkspaceAuditSummary, type WorkspaceDocument, type WorkspaceOverviewData,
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
export type Progress = { type: 'thought'; step: number; message: string } | { type: 'delta'; text: string; trust: string };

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

export function validOverview(x: unknown): x is WorkspaceOverviewData {
    return obj(x) && validMode(x) && one(x.service_mode, ['ready', 'recovery_required']) &&
        nullable(x.write_busy, bool) && count(x.total_docs) && count(x.searchable_doc_count) &&
        x.searchable_doc_count <= x.total_docs && validAudit(x.audit) && list(x.recent_docs, 6, doc) &&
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
    const components: WorkspaceComponent[] = [];
    let invalidated = false, errored = false, done = false, text = '';

    function accept(x: unknown): boolean {
        if (!obj(x) || done || errored) return false;
        if (!meta) {
            if (x.type !== 'meta' || x.protocol !== 'workspace_stream_v1' || !named(x.turn_id) ||
                x.turn_id.length > 64 || !validMode(x)) return false;
            meta = x as unknown as Meta;
            return true;
        }
        if (x.type === 'error') {
            errored = true;
            return true;
        }
        if (!route) {
            if (x.type !== 'route' || !validRoute(x, origReq)) return false;
            route = x;
            return true;
        }
        if (x.type === 'done') {
            done = x.completed === true && !!sourceFrame;
            return done;
        }
        if (sourceFrame) return false;
        switch (x.type) {
            case 'thought':
                if (!count(x.step) || !named(x.message)) return false;
                progress?.({ type: 'thought', step: x.step, message: x.message });
                return true;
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
        method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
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
