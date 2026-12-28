'use client';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { BookOpen, Upload, FileText, CheckCircle2, Clock } from 'lucide-react';
import WikiCard from '@/components/WikiCard';
import { PageHeader } from '@/components/ui/PageHeader';
import { StatTile } from '@/components/ui/StatTile';
import { EmptyState } from '@/components/ui/EmptyState';
import { Button } from '@/components/ui/Button';
import { Skeleton } from '@/components/ui/Skeleton';
import { useToast } from '@/components/ui/Toast';
import {
    fetchWikiIndex, fetchJobStatus, jobPending, parseGen,
    type DocJobReceipt, type JobStatusResponse,
    deleteDoc,
    recompileDoc,
    getCompileErrorMessage,
    getUserFacingErrorMessage,
    type DocMeta,
    type WikiIndexData,
} from '@/lib/api';

const filters = [
    ['all', '全部'], ['compiled', '已编译'], ['pending', '编译中 / 待编译'], ['error', '编译失败 / 历史异常'],
] as const;
type Filter = typeof filters[number][0];

function statusGroup(status: DocMeta['status']) {
    if (status === 'compiled') return 'compiled';
    if (status === 'raw' || status === 'compiling' || status === 'legacy_raw') return 'pending';
    if (status === 'error' || status === 'legacy_error') return 'error';
}

function pendingJobs(data: WikiIndexData) {
    return [data.active_job, ...data.documents.map(d => d.latest_job)]
        .filter((job): job is DocJobReceipt => !!job && jobPending(job));
}

export default function WikiPage() {
    const router = useRouter();
    const { push: pushToast } = useToast();
    const [docs, setDocs] = useState<DocMeta[]>([]);
    const [total, setTotal] = useState(0);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);

    const [filter, setFilter] = useState<Filter>('all');
    useEffect(() => {
        const sync = () => {
            const value = new URLSearchParams(window.location.search).get('status');
            setFilter(filters.find(([key]) => key === value)?.[0] ?? 'all');
        };
        sync();
        window.addEventListener('popstate', sync);
        return () => window.removeEventListener('popstate', sync);
    }, []);

    function selectFilter(next: Filter) {
        const url = new URL(window.location.href);
        if (next === 'all') url.searchParams.delete('status');
        else url.searchParams.set('status', next);
        if (url.href !== window.location.href) window.history.pushState(null, '', url);
        setFilter(next);
    }

    const [snapshot, setSnapshot] = useState<WikiIndexData>();
    const [trackedJobs, setTrackedJobs] = useState<Record<string, string>>({});
    const finished = useRef(new Set<string>());
    const stopped = useRef(new Set<string>());

    // E004: 跟踪各文档上一份快照状态;首轮快照不弹 Toast(历史 error 不算新失败)
    const statusByIdRef = useRef(new Map<string, DocMeta['status']>());
    const initializedRef = useRef(false);
    const pollInFlightRef = useRef(false);

    // E004-FIX-01:本地变更纪元 + 请求序号守卫。
    // 重编译等本地变更乐观写入前同步推进纪元;每个目录请求发出时捕获纪元并分配序号;
    // 响应仅在「纪元未变且序号不落后于已应用序号」时才允许落地,过期响应一律丢弃。
    const mutationEpochRef = useRef(0);
    const requestSequenceRef = useRef(0);
    const latestAppliedSequenceRef = useRef(0);

    // 单一快照应用入口:先算状态迁移并弹 Toast,再更新 state(Updater 内无副作用)
    const applySnapshot = useCallback((data: WikiIndexData, notify: boolean) => {
        if (notify && initializedRef.current) {
            for (const doc of data.documents) {
                const previous = statusByIdRef.current.get(doc.id);
                if ((previous === 'raw' || previous === 'compiling') && doc.status === 'error') {
                    pushToast(getCompileErrorMessage(doc.error_code), 'error');
                }
            }
        }
        statusByIdRef.current = new Map(data.documents.map(doc => [doc.id, doc.status]));
        initializedRef.current = true;
        setSnapshot(data);
        const discovered = pendingJobs(data).filter(job => !stopped.current.has(job.job_id));
        if (discovered.length) setTrackedJobs(prev => {
            if (discovered.every(job => prev[job.job_id] === job.doc_id)) return prev;
            const next = { ...prev };
            for (const job of discovered) next[job.job_id] = job.doc_id;
            return next;
        });
        setDocs(data.documents);
        setTotal(data.total_docs);
    }, [pushToast]);

    // 受保护的目录加载:初始加载与轮询共用;返回响应是否真正被应用
    const loadSnapshot = useCallback(async (notify: boolean): Promise<{ applied: boolean; data?: WikiIndexData }> => {
        const requestEpoch = mutationEpochRef.current;
        const requestSequence = ++requestSequenceRef.current;
        const data = await fetchWikiIndex();
        if (requestEpoch !== mutationEpochRef.current) return { applied: false };
        if (requestSequence < latestAppliedSequenceRef.current) return { applied: false };
        applySnapshot(data, notify);
        latestAppliedSequenceRef.current = requestSequence;
        return { applied: true, data };
    }, [applySnapshot]);

    useEffect(() => {
        loadSnapshot(false)
            .catch(e => setError(getUserFacingErrorMessage(e, '知识库加载失败，请稍后重试')))
            .finally(() => setLoading(false));
    }, [loadSnapshot]);

    // E004: 任一文档编译中时,每 3s 条件轮询;全部进入终态自动停止;飞行中去重
    const writeBusy = snapshot?.write_busy === true;
    const hasPending = docs.some(d => d.status === 'raw' || d.status === 'compiling' || jobPending(d.latest_job))
        || jobPending(snapshot?.active_job) || writeBusy || Object.keys(trackedJobs).length > 0;
    useEffect(() => {
        if (!hasPending) return;
        const timer = window.setInterval(async () => {
            if (pollInFlightRef.current) return;
            pollInFlightRef.current = true;
            try {
                const stop = (id: string) => {
                    stopped.current.add(id);
                    setTrackedJobs(prev => {
                        const next = { ...prev };
                        delete next[id];
                        return next;
                    });
                };
                const terminal: JobStatusResponse[] = [];
                for (const [id, docId] of Object.entries(trackedJobs)) {
                    if (stopped.current.has(id)) continue;
                    try {
                        const job = await fetchJobStatus(id);
                        if (job.job_id === id && job.doc_id === docId && !jobPending(job)) terminal.push(job);
                    } catch (error) {
                        if ((error as { status?: number })?.status === 404) stop(id);
                    }
                }
                const { applied, data } = await loadSnapshot(true);
                if (!applied || !data) return;
                for (const job of terminal) {
                    const success = job.state === 'COMMITTED';
                    if (success ? !(parseGen(data.generation_id) >= parseGen(job.generation_id))
                        : pendingJobs(data).some(j => j.job_id === job.job_id)) continue;
                    const key = job.job_id + '/' + job.state;
                    if (!finished.current.has(key)) {
                        finished.current.add(key);
                        const completed = job.kind === 'delete' ? '文档已下线'
                            : job.kind === 'recompile' ? '重编译已完成' : '新版本已生效';
                        pushToast(success ? completed : getCompileErrorMessage(job.error_code),
                            success ? 'success' : 'error');
                    }
                    stop(job.job_id);
                }
            } catch {
                // 瞬时轮询失败不覆盖上一份可用目录
            } finally {
                pollInFlightRef.current = false;
            }
        }, 3000);
        return () => window.clearInterval(timer);
    }, [hasPending, loadSnapshot, trackedJobs, pushToast]);

    const counts = { all: docs.length, compiled: 0, pending: 0, error: 0 };
    const visibleDocs = docs.filter(doc => {
        const group = statusGroup(doc.status);
        if (group) counts[group]++;
        return filter === 'all' || group === filter;
    });
    const pendingDocIds = new Set(docs.filter(d => d.status === 'raw' || d.status === 'compiling'
        || d.status === 'legacy_raw' || jobPending(d.latest_job)).map(d => d.id));
    const activeJob = snapshot?.active_job;
    if (activeJob && jobPending(activeJob)) pendingDocIds.add(activeJob.doc_id);
    const unlistedActiveUpload = activeJob && jobPending(activeJob) && activeJob.kind === 'upload'
        && !docs.some(d => d.id === activeJob.doc_id) ? activeJob : null;
    const rollingBack = unlistedActiveUpload?.state === 'ROLLBACKING';
    const uploadState = rollingBack ? '正在回滚上传' : '正在编译上传的文档';

    return (
        <div className="mx-auto max-w-6xl px-6 py-10">
            <PageHeader
                icon={BookOpen}
                title="知识库仪表盘"
                subtitle="零向量数据库 · Context Stuffing 检索引擎"
                action={
                    <Link href="/upload">
                        <Button><Upload size={16} />上传文档</Button>
                    </Link>
                }
            />

            {/* 编译中提示(保留 testid) */}
            {hasPending && (
                <p data-testid="compiling-hint" className="mt-3 flex items-center gap-2 text-[13px] font-medium text-warning-ink">
                    <span className="spin inline-block h-3 w-3 rounded-full border-2 border-warning border-t-transparent" />
                    {snapshot?.library_mode ? '正在同步发布状态，每3秒自动刷新…' : '有文档编译中，每3秒自动刷新…'}
                </p>
            )}

            {unlistedActiveUpload && (
                <p data-testid="inflight-upload-banner" role="status"
                    className="mt-2 rounded-md bg-warning-soft p-3 text-sm text-warning-ink">
                    {uploadState} · {unlistedActiveUpload.doc_id}
                </p>
            )}

            {snapshot?.recent_unpublished_jobs?.map(job => (
                <p key={job.job_id} role="status" className="mt-2 rounded-md bg-danger-soft p-3 text-sm text-danger-ink">
                    上传未发布 · {job.doc_id} · {getCompileErrorMessage(job.error_code)}
                </p>
            ))}

            {/* 统计瓦片(替代裸文本统计;保留 doc-count testid) */}
            <div className="mt-6 grid grid-cols-2 gap-3 sm:grid-cols-3">
                <StatTile icon={FileText} label="文档总数" value={<span data-testid="doc-count">{total}</span>} />
                <StatTile icon={CheckCircle2} label="已编译" value={counts.compiled} tone="success" />
                <StatTile icon={Clock} label="编译中 / 待编译" value={<span data-testid="pending-count">{pendingDocIds.size}</span>}
                    tone={pendingDocIds.size > 0 ? 'warning' : 'default'} />
            </div>

            {/* 加载:骨架屏(替代裸 spinner) */}
            {loading && (
                <div className="mt-8 grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-4">
                    {Array.from({ length: 6 }).map((_, i) => (
                        <div key={i} className="rounded-lg border border-line bg-surface p-4 shadow-card">
                            <Skeleton className="h-5 w-20 rounded-full" />
                            <Skeleton className="mt-3 h-4 w-3/4" />
                            <Skeleton className="mt-2 h-3 w-full" />
                            <Skeleton className="mt-1.5 h-3 w-5/6" />
                        </div>
                    ))}
                </div>
            )}

            {/* 错误 */}
            {error && (
                <div role="alert" className="mt-6 rounded-lg border border-danger/25 bg-danger-soft px-4 py-3 text-[13px] text-danger-ink">
                    ⚠ 加载失败:{error}
                </div>
            )}

            {/* 空态(保留 testid;带引导) */}
            {!loading && !error && docs.length === 0 && (
                <div className="mt-8" data-testid="empty-state">
                    <EmptyState
                        icon={FileText}
                        title={unlistedActiveUpload ? uploadState : '暂无文档'}
                        description={unlistedActiveUpload
                            ? (rollingBack ? '文档尚未发布，回滚完成后可重新上传。' : '发布完成后，文档会自动显示在这里。')
                            : '上传第一份文件,开始构建你的港口智慧化知识库。'}
                        action={!unlistedActiveUpload && (
                            <Link href="/upload">
                                <Button><Upload size={16} />去上传</Button>
                            </Link>
                        )}
                    />
                </div>
            )}

            {!loading && docs.length > 0 && (
                <div role="group" aria-label="按编译状态筛选" className="mt-6 flex flex-wrap gap-2">
                    {filters.map(([key, label]) => (
                        <button key={key} aria-pressed={filter === key} onClick={() => selectFilter(key)}
                            className={`rounded-lg border px-3 py-1.5 text-sm ${filter === key
                                ? 'border-accent bg-accent text-white'
                                : 'border-line bg-surface text-ink-2 hover:bg-hover'}`}>
                            {label} <span className="tabular-nums">{counts[key]}</span>
                        </button>
                    ))}
                </div>
            )}

            {!loading && docs.length > 0 && visibleDocs.length === 0 && (
                <div data-testid="filter-empty-state" className="mt-8 text-center text-sm text-ink-2">
                    当前筛选下没有文档。
                    <button className="ml-2 text-accent hover:underline" onClick={() => selectFilter('all')}>查看全部</button>
                </div>
            )}

            {/* 卡片网格(挂载错落) */}
            {!loading && visibleDocs.length > 0 && (
                <div className="mt-8 grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-4">
                    {visibleDocs.map((doc, i) => (
                        <div key={doc.id} className="fade-in-up" style={{ animationDelay: `${Math.min(i, 8) * 40}ms` }}>
                            <WikiCard
                                doc={doc}
                                writeBusy={writeBusy || Object.keys(trackedJobs).length > 0 || jobPending(snapshot?.active_job)}
                                onExpand={id => router.push(`/wiki/${id}`)}
                                onDelete={async id => {
                                    try {
                                        await deleteDoc(id);
                                        // 本地变更:推进纪元使此前发出的目录响应失效,再乐观移除
                                        mutationEpochRef.current += 1;
                                        statusByIdRef.current.delete(id);
                                        setDocs(ds => ds.filter(d => d.id !== id));
                                        setTotal(t => Math.max(0, t - 1));
                                        pushToast('文档已删除', 'success');
                                    } catch (e) {
                                        pushToast(getUserFacingErrorMessage(e, '删除失败，请稍后重试'), 'error');
                                    }
                                }}
                                onRecompile={async id => {
                                    try {
                                        const response = await recompileDoc(id);
                                        // 本地变更纪元 +1 与乐观编译中写在同一同步块内(中间无 await):
                                        // 此前发出的轮询/加载响应落地时纪元不匹配,一律丢弃
                                        mutationEpochRef.current += 1;
                                        if (response?.job_id) {
                                            const jobId = response.job_id;
                                            setTrackedJobs(prev => ({ ...prev, [jobId]: id }));
                                            setDocs(current => current.map(d => d.id !== id ? d : { ...d, latest_job: {
                                                job_id: jobId, doc_id: id, kind: 'recompile', state: 'PREPARED',
                                                base_generation_id: response.base_generation_id ?? snapshot?.generation_id ?? '',
                                                generation_id: null, target_compile_id: null, target_doc_version_id: d.doc_version_id ?? null,
                                                error_code: null,
                                            } }));
                                            return;
                                        }
                                        statusByIdRef.current.set(id, 'compiling');
                                        setDocs(current => current.map(doc => (
                                            doc.id === id
                                                ? { ...doc, status: 'compiling', error_code: undefined }
                                                : doc
                                        )));
                                        // 成功不弹 Toast:编译中提示条已反馈,结果由下一轮轮询统一通知
                                    } catch (e) {
                                        pushToast(getUserFacingErrorMessage(e, '重编译失败，请稍后重试'), 'error');
                                    }
                                }}
                            />
                        </div>
                    ))}
                </div>
            )}
        </div>
    );
}
