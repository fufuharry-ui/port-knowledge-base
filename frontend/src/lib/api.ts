/**
 * src/lib/api.ts — 知识库 API 客户端
 * 封装所有后端 REST API 调用，提供类型安全接口
 */

export const API_BASE =
    process.env.NEXT_PUBLIC_API_BASE ?? 'http://localhost:8000';

// ─── 类型定义 ─────────────────────────────────────────────────────────────────

/** 文档终态编译/回滚失败的稳定机器错误码(见 raw meta error_code) */
export type DocumentCompileErrorCode =
    | 'model_quota'
    | 'llm_configuration'
    | 'service_unavailable'
    | 'timeout'
    | 'document_processing'
    | 'compile_failed'
    | 'interrupted'
    | 'legacy_rollback'
    | 'invalid_ontology'
    | 'rollback_failed';

/** 请求级拒绝的稳定机器错误码(见 409/503 detail.code) */
export type CompileRequestErrorCode =
    | 'compile_in_progress'
    | 'knowledge_base_busy'
    | 'compile_transaction_unavailable'
    | 'invalid_ontology'
    | 'v2_publish_required'
    | 'legacy_app_write_disabled'
    | 'recovery_required';

/** 后端编译/回滚/请求拒绝的稳定机器错误码(见 detail.code) */
export type CompileErrorCode = DocumentCompileErrorCode | CompileRequestErrorCode;

/** 错误码 → 固定中文用户文案(不暴露后端原始 detail) */
const COMPILE_ERROR_MESSAGES: Record<CompileErrorCode, string> = {
    model_quota: '模型服务额度不足，请联系管理员恢复额度后重试',
    compile_in_progress: '该文档正在编译，请稍后再试',
    knowledge_base_busy: '知识库正在执行编译任务，请稍后重试',
    compile_transaction_unavailable: '编译任务暂时无法创建，请稍后重试或联系管理员',
    recovery_required: '知识库正在恢复或需要管理员处理，暂不可用',
    llm_configuration: '模型服务暂不可用，请联系管理员检查配置',
    service_unavailable: '编译服务暂不可用，请稍后重试',
    timeout: '编译服务响应超时，请稍后重试',
    document_processing: '文档编译未完成，请检查文件内容后重试',
    compile_failed: '编译失败，请稍后重试或联系管理员',
    interrupted: '编译任务因服务重启中断，旧版本已恢复，请重新编译',
    rollback_failed: '编译失败，旧版本恢复异常，请联系管理员',
    legacy_rollback: '上次编译任务已回滚，当前版本保持可用，请稍后重试',
    invalid_ontology: '本体结构校验未通过，操作已取消，现有版本保持不变',
    v2_publish_required: '当前知识库尚未启用版本发布模式，暂不支持原件换版',
    legacy_app_write_disabled: '旧版写入入口已停用，请通过正式接口操作',
};

/** 已知错误码映射为固定文案;未知/缺失错误码回退到通用编译失败文案 */
export function getCompileErrorMessage(code?: string | null): string {
    return code && Object.prototype.hasOwnProperty.call(COMPILE_ERROR_MESSAGES, code)
        ? COMPILE_ERROR_MESSAGES[code as CompileErrorCode] : COMPILE_ERROR_MESSAGES.compile_failed;
}

/** 结构化 API 错误:仅携带安全文案、HTTP 状态和稳定机器码 */
export class ApiError extends Error {
    constructor(
        message: string,
        public readonly status: number,
        public readonly code?: string,
    ) {
        super(message);
        this.name = 'ApiError';
    }
}

/** 无 detail.code 时按状态码给出安全通用文案 */
function statusMessage(status: number): string {
    if (status === 404) return '未找到对应文档';
    if (status === 422) return '文件无法处理，请检查格式和内容后重试';
    if (status >= 500) return '服务暂不可用，请稍后重试';
    return '请求未完成，请稍后重试';
}

/**
 * 把任意捕获值映射为可展示给用户的文案:
 * ApiError 已含安全文案直接透传;网络层 TypeError 映射为固定网络文案;
 * 其余任意 Error 一律回退,不暴露原始 message(可能含密钥/堆栈)。
 */
export function getUserFacingErrorMessage(error: unknown, fallback: string): string {
    if (error instanceof ApiError) return error.message;
    if (error instanceof TypeError) return '网络连接异常，请检查连接后重试';
    return fallback;
}

export interface DocMeta {
    id: string;
    title?: string;
    status?: 'raw' | 'compiling' | 'compiled' | 'error' | 'deleted' | 'legacy_raw' | 'legacy_error';
    char_count?: number;
    language?: string;
    ingested_at?: string | null;
    generation_id?: string;
    doc_version_id?: string;
    compile_id?: string | null;
    original_present?: boolean;
    searchable?: boolean;
    approval_status?: string;
    file_hash?: string;
    latest_job?: DocJobReceipt | null;
    source_type?: string;
    abstract_short?: string;
    ontology_terms?: string[];
    /** 文档终态编译/回滚失败的稳定机器错误码;展示文案由 getCompileErrorMessage 派生 */
    error_code?: DocumentCompileErrorCode;
}

export interface DocJobReceipt {
    job_id: string;
    doc_id: string;
    kind: 'upload' | 'recompile' | 'new_version' | 'delete';
    state: 'PREPARED' | 'SCHEDULED' | 'RUNNING' | 'ROLLBACKING' | 'COMMITTED' | 'ROLLED_BACK';
    base_generation_id: string;
    generation_id: string | null;
    target_doc_version_id: string | null;
    target_compile_id: string | null;
    error_code: DocumentCompileErrorCode | null;
}

export type JobStatusResponse = Omit<DocJobReceipt,
    'doc_id' | 'kind' | 'base_generation_id' | 'target_doc_version_id' | 'target_compile_id'> & {
    kind: DocJobReceipt['kind'] | 'bootstrap';
    doc_id: string | null;
    base_generation_id: string | null;
    target_doc_version_id?: string | null;
    target_compile_id?: string | null;
};

export function jobPending(job?: DocJobReceipt | JobStatusResponse | null) {
    return !!job && job.state !== 'COMMITTED' && job.state !== 'ROLLED_BACK';
}

export function parseGen(value?: string | null) {
    return value && /^G[1-9][0-9]*$/.test(value) ? Number(value.slice(1)) : NaN;
}

export interface DocVersionItem {
    doc_version_id: string;
    title: string;
    source_type: string | null;
    char_count: number | null;
    ingested_at: string | null;
    file_hash: string | null;
    original_present: boolean;
    approval_status: string;
    first_generation_id: string;
    compile_id: string | null;
    is_current: boolean;
}

export interface DocVersionsResponse {
    doc_id: string;
    generation_id: string;
    current_doc_version_id: string;
    current_compile_id: string | null;
    latest_job: DocJobReceipt | null;
    versions: DocVersionItem[];
}

export interface UploadVersionResult {
    status: 'processing';
    filename: string;
    job_id: string;
    doc_id: string;
    base_generation_id: string;
    target_doc_version_id: string;
    target_compile_id: string;
}

export interface WikiIndexData {
    library_mode?: 'v2_active';
    generation_id?: string;
    write_busy?: boolean;
    active_job?: DocJobReceipt | null;
    recent_unpublished_jobs?: DocJobReceipt[];
    total_docs: number;
    documents: DocMeta[];
}

export interface GraphNode {
    id: string;
    title?: string;
}

export interface GraphEdge {
    source: string;
    target: string;
    type: string;
    confidence?: number;
}

export interface GraphData {
    generation_id?: string;
    nodes: GraphNode[];
    edges: GraphEdge[];
}

export interface SearchSource {
    doc_id: string;
    title?: string;
}

export interface SearchResult {
    answer: string;
    sources: SearchSource[];
}

export interface UploadResult {
    job_id?: string | null;
    generation_id?: string;
    base_generation_id?: string;
    doc_id?: string;
    title?: string;
    status?: string;
    char_count?: number;
    skipped?: boolean;
    message?: string;
}

// ─── Big-Loop #4: 推理能力类型(本体/实体图谱/一致性) ──────────────────────

export interface OntologyNode {
    term: string;
    parent: string | null;
    definition?: string;
    children?: OntologyNode[];
}

export interface OntologyData {
    ontology_tree: OntologyNode[];
    total_nodes: number;
    last_updated?: string | null;
    generation_id?: string;
}

export interface EntityGraphData {
    term: string;
    depth: number;
    neighbors: string[];
    edges: Array<{
        source: string;
        target: string;
        type?: string;
        confidence?: number;
        evidence?: string;
        doc_id?: string;
    }>;
    total_edges: number;
}

export interface Contradiction {
    doc_a: string;
    doc_b: string;
    conflict_point?: string;
    reasoning_chain?: string;
    confidence?: number;
    detected_at?: string;
}

export type AuditState = 'not_run' | 'legacy_unverified' | 'corrupt_report' |
    'no_candidates' | 'failed' | 'partial' | 'completed';

export interface PairResult extends Contradiction {
    pair_key: string;
    outcome: 'conflict' | 'no_conflict' | 'timeout' | 'llm_error' | 'missing_evidence' | 'parse_error' | 'pending';
    retryable: boolean;
    error?: string;
    pair_evidence_hash?: string | null;
    verified_run_id?: string;
    verdict_seq?: number;
    source?: 'current' | 'carried_forward' | 'suspended';
}

export interface AuditRun {
    schema_version?: number;
    run_id?: string;
    run_status?: AuditState;
    total: number;
    conflicts_count?: number;
    conflict_count?: number;
    no_conflict_count?: number;
    candidates_checked?: number;
    candidates_total?: number;
    judged_count?: number;
    failed_count?: number;
    pending_count?: number;
    last_updated?: string | null;
    pair_results?: PairResult[];
    failed_pairs?: PairResult[];
    contradictions: Contradiction[];
    effective_contradictions?: Contradiction[];
    effective_pair_verdicts?: Record<string, PairResult>;
    persisted?: boolean;
    publish_confirmed?: boolean;
    input_current?: boolean | null;
    input_check_error?: string | null;
    input_error?: string | null;
    duration_ms?: number;
    batch_count?: number;
    disk_state?: 'unchanged' | 'confirmed' | 'replaced_unverified' | 'unreadable';
    persistence_error?: string;
}

export interface ConsistencyReport extends AuditRun {
    generation_id?: string;
    status: string;
    error_code?: string;
    message?: string;
    last_complete_report?: (AuditRun & { available: true }) |
        { available: false; reason: string; run_id: string } | null;
}

export interface RetryRequest {
    retry_failed_only?: boolean;
    base_run_id?: string;
}

const auditErrors: Record<string, string> = {
    stale_run: '报告已变化，请刷新后重试',
    input_changed: '知识库已更新，请重新稽核',
    no_retryable_pairs: '当前报告无可重试项',
    legacy_report_not_retryable: '旧版报告不支持定向重试，请重新稽核',
    corrupt_report: '报告损坏，请重新稽核',
    consistency_busy: '已有稽核正在进行，请稍后再试',
    compile_in_progress: '知识库正在编译或删除文档，请稍后重试',
    recovery_required: COMPILE_ERROR_MESSAGES.recovery_required,
    model_quota: COMPILE_ERROR_MESSAGES.model_quota,
    llm_configuration: COMPILE_ERROR_MESSAGES.llm_configuration,
    timeout: '模型响应超时',
    authentication: '模型服务认证失败，请联系管理员',
    llm_error: '模型服务异常',
    missing_evidence: '文档证据缺失或不可读',
    parse_error: '模型返回的判定无效',
    pending: '尚未提交判定',
    invalid_input: '索引或关系数据不可用',
    publication_failed: '报告写入或发布确认失败',
};

export function auditMessage(code?: string | null) {
    return code && Object.hasOwn(auditErrors, code) ? auditErrors[code] : '稽核未完成，请稍后重试';
}

// ─── 内部工具 ─────────────────────────────────────────────────────────────────

async function handleResponse<T>(res: Response, messageForCode = getCompileErrorMessage): Promise<T> {
    let payload: unknown;
    if (typeof res.text === 'function') {
        // 真实 Response:单次消费 body,JSON 解析失败按无 payload 处理
        const text = await res.text();
        if (text) {
            try {
                payload = JSON.parse(text);
            } catch {
                payload = undefined;
            }
        }
    } else if (typeof (res as { json?: unknown }).json === 'function') {
        // 兼容仅提供 json() 的轻量测试桩(真实 Response 总有 text())
        try {
            payload = await (res as unknown as { json: () => Promise<unknown> }).json();
        } catch {
            payload = undefined;
        }
    }
    if (!res.ok) {
        const detail = payload && typeof payload === 'object'
            ? (payload as { detail?: unknown }).detail
            : undefined;
        const code = detail && typeof detail === 'object'
            ? (detail as { code?: unknown }).code
            : undefined;
        const stableCode = typeof code === 'string' ? code : undefined;
        const message = stableCode
            ? messageForCode(stableCode)
            : statusMessage(res.status);
        throw new ApiError(message, res.status, stableCode);
    }
    return payload as T;
}

// ─── API 方法 ─────────────────────────────────────────────────────────────────

/** 获取 Wiki 仪表盘统计快照 */
export async function fetchWikiIndex(): Promise<WikiIndexData> {
    const res = await fetch(`${API_BASE}/api/v1/wiki/index`);
    return handleResponse<WikiIndexData>(res);
}

/** 获取全局知识图谱数据 */
export async function fetchGraph(signal?: AbortSignal): Promise<GraphData> {
    const res = await fetch(`${API_BASE}/api/v1/graph`, { signal });
    return handleResponse<GraphData>(res);
}

/** 同步检索（JSON 响应） */
export async function searchSync(query: string): Promise<SearchResult> {
    if (!query.trim()) {
        throw new Error('查询不能为空');
    }
    const res = await fetch(`${API_BASE}/api/v1/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query, stream: false }),
    });
    return handleResponse<SearchResult>(res);
}

/** 构造 SSE 流式检索 URL */
export function buildStreamUrl(query: string): string {
    return `${API_BASE}/api/v1/search/stream?q=${encodeURIComponent(query)}`;
}

/** 上传文件 */
export async function uploadFile(file: File): Promise<UploadResult> {
    const formData = new FormData();
    formData.append('file', file);
    const res = await fetch(`${API_BASE}/api/v1/upload`, {
        method: 'POST',
        body: formData,
    });
    return handleResponse<UploadResult>(res);
}

/** 获取单文档详情 */
export async function fetchDocDetail(docId: string, signal?: AbortSignal): Promise<DocMeta> {
    const res = await fetch(`${API_BASE}/api/v1/docs/${encodeURIComponent(docId)}`, { signal });
    return handleResponse<DocMeta>(res);
}

/** 获取所有文档列表 */
export async function fetchDocList(): Promise<{ documents: DocMeta[]; total: number }> {
    const res = await fetch(`${API_BASE}/api/v1/docs`);
    return handleResponse(res);
}

/** 手动触发关系重算 */
export async function triggerRelate(docId: string): Promise<{ message: string }> {
    const res = await fetch(`${API_BASE}/api/v1/relate/${docId}`, { method: 'POST' });
    return handleResponse(res);
}

/** 删除文档 + 全部产物 + 清理引用(Loop #10) */
export async function deleteDoc(docId: string): Promise<{ status: string; removed: boolean }> {
    const res = await fetch(`${API_BASE}/api/v1/docs/${docId}`, { method: 'DELETE' });
    return handleResponse(res);
}

/** 重置文档状态并触发重编译(error 文档重试,Loop #10) */
export async function recompileDoc(docId: string): Promise<{
    status: string; doc_id?: string; job_id?: string; base_generation_id?: string;
}> {
    const res = await fetch(`${API_BASE}/api/v1/docs/${docId}/recompile`, { method: 'POST' });
    return handleResponse(res);
}

// ─── Big-Loop #4: 推理能力 API(本体/实体图谱/一致性) ──────────────────────────

/** 获取全局本体树 (Loop #1) */
export async function fetchOntology(): Promise<OntologyData> {
    const res = await fetch(`${API_BASE}/api/v1/ontology`);
    return handleResponse<OntologyData>(res);
}

/** 获取术语的实体邻居图谱 (Loop #2)。depth 默认 1。 */
export async function fetchEntityGraph(term: string, depth: number = 1): Promise<EntityGraphData> {
    const url = `${API_BASE}/api/v1/entity-graph?term=${encodeURIComponent(term)}&depth=${depth}`;
    const res = await fetch(url);
    return handleResponse<EntityGraphData>(res);
}

/** GET 和普通 POST 保持无额外参数的调用形式。 */
export async function fetchConsistency(signal?: AbortSignal): Promise<ConsistencyReport> {
    const url = `${API_BASE}/api/v1/consistency`;
    const res = await (signal ? fetch(url, { signal }) : fetch(url));
    return handleResponse<ConsistencyReport>(res, auditMessage);
}

export async function triggerConsistencyCheck(options?: RetryRequest, signal?: AbortSignal): Promise<ConsistencyReport> {
    const init: RequestInit = { method: 'POST' };
    if (signal) init.signal = signal;
    if (options) {
        init.headers = { 'Content-Type': 'application/json' };
        init.body = JSON.stringify(options);
    }
    const res = await fetch(`${API_BASE}/api/v1/consistency`, init);
    return handleResponse<ConsistencyReport>(res, auditMessage);
}

export async function uploadDocVersion(docId: string, file: File): Promise<UploadVersionResult> {
    const body = new FormData();
    body.append('file', file);
    return handleResponse(await fetch(`${API_BASE}/api/v1/docs/${encodeURIComponent(docId)}/versions`,
        { method: 'POST', body }));
}

export async function fetchDocVersions(docId: string, signal?: AbortSignal): Promise<DocVersionsResponse> {
    return handleResponse(await fetch(`${API_BASE}/api/v1/docs/${encodeURIComponent(docId)}/versions`, { signal }));
}

export async function fetchJobStatus(jobId: string, signal?: AbortSignal): Promise<JobStatusResponse> {
    return handleResponse(await fetch(`${API_BASE}/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal }));
}

export interface WorkspaceAuditSummary {
    run_id: string | null;
    run_status: AuditState;
    archived_run_status: AuditState | null;
    persisted: boolean | null;
    publish_confirmed: boolean | null;
    disk_state: 'unchanged' | 'confirmed' | 'replaced_unverified' | 'unreadable' | null;
    input_current: boolean | null;
    candidates_total: number | null;
    candidates_checked: number | null;
    judged_count: number | null;
    failed_count: number | null;
    pending_count: number | null;
    total: number | null;
    conflicts_count: number | null;
    effective_conflicts_count: number | null;
    last_updated: string | null;
    clean_verified: boolean;
}

export interface WorkspaceRef {
    doc_id: string;
    doc_version_id: string | null;
    compile_id: string | null;
}

export interface WorkspaceSourceItem extends WorkspaceRef {
    title: string;
}

export interface WorkspaceDocument extends WorkspaceSourceItem {
    ingested_at: string | null;
    char_count: number | null;
    source_type: string | null;
    searchable: boolean;
    status: string;
}

export interface WorkspaceOverviewData {
    library_mode: 'v1' | 'v2_active';
    generation_id: string | null;
    service_mode: 'ready' | 'recovery_required';
    write_busy: boolean | null;
    total_docs: number;
    searchable_doc_count: number;
    status_counts?: { compiled: number; pending: number; error: number };
    audit: WorkspaceAuditSummary;
    recent_docs: WorkspaceDocument[];
}

export interface WorkspaceContext {
    doc_id?: string;
    doc_version_id?: string;
    compile_id?: string;
    term?: string;
    mode_hint?: 'auto' | 'direct' | 'qa' | 'compare';
    compare_doc_ids?: string[];
    compare_versions?: Record<string, string>;
    compare_compile_ids?: Record<string, string>;
}

export interface WorkspaceTurnRequest {
    query: string;
    history?: Array<{ role: 'user' | 'assistant'; content: string }>;
    context?: WorkspaceContext;
}

export function workspaceHref(doc: Pick<DocMeta, 'id' | 'doc_version_id' | 'compile_id'>) {
    const params = new URLSearchParams({ doc: doc.id });
    if (doc.doc_version_id) params.set('ver', doc.doc_version_id);
    if (doc.compile_id) params.set('cid', doc.compile_id);
    return `/workspace?${params}`;
}

export async function fetchWorkspaceOverview(signal?: AbortSignal): Promise<WorkspaceOverviewData> {
    return handleResponse(await fetch(`${API_BASE}/api/v1/workspace/overview`, { signal, cache: 'no-store' }));
}

export interface WorkspaceEvidenceRequest {
    doc_id: string;
    ver?: string;
    cid?: string;
    section?: string;
    offset?: number;
    limit?: number;
}

export interface WorkspaceEvidenceSection {
    title: string;
    char_start: number;
    char_end: number;
}

export interface WorkspaceEvidenceData {
    library_mode: 'v1' | 'v2_active';
    generation_id: string | null;
    doc: WorkspaceDocument;
    summary: { trust: 'v1_compat' | 'compiled_artifact'; abstract: string } | null;
    content_kind: 'extracted_text';
    original_present: boolean | null;
    requested_ver_matched: boolean | null;
    requested_cid_matched: boolean | null;
    notices: Array<{ code: string; doc_id: string }>;
    body_available: boolean;
    body_sha256: string | null;
    total_chars: number;
    offset: number;
    limit: number;
    slice_chars: number;
    body_slice: string;
    has_more: boolean;
    next_offset: number | null;
    sections: WorkspaceEvidenceSection[];
    sections_truncated: boolean;
    matched_section: WorkspaceEvidenceSection | null;
    section_ambiguous: boolean;
}

export async function fetchWorkspaceEvidence(req: WorkspaceEvidenceRequest, signal?: AbortSignal): Promise<WorkspaceEvidenceData> {
    const params = new URLSearchParams();
    for (const k of ['ver', 'cid', 'section', 'offset', 'limit'] as const) {
        if (req[k] !== undefined) params.set(k, String(req[k]));
    }
    const url = `${API_BASE}/api/v1/workspace/evidence/${encodeURIComponent(req.doc_id)}`;
    return handleResponse(await fetch(params.size ? `${url}?${params}` : url, { signal, cache: 'no-store' }));
}
