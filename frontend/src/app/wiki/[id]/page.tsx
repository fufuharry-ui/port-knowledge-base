'use client';
import React, { useEffect, useRef, useState } from 'react';
import { useParams } from 'next/navigation';
import DocHub, { aggregateRelatedDocs, type RelatedDoc, type DocContradiction } from '@/components/DocHub';
import { Card } from '@/components/ui/Card';
import { Skeleton, SkeletonText } from '@/components/ui/Skeleton';
import {
    fetchConsistency, fetchDocDetail, fetchDocVersions, fetchGraph, fetchJobStatus,
    getCompileErrorMessage, getUserFacingErrorMessage, jobPending, parseGen, uploadDocVersion,
    type ConsistencyReport, type DocJobReceipt, type DocMeta, type DocVersionsResponse,
    type GraphData, type JobStatusResponse,
} from '@/lib/api';

interface View {
    doc: DocMeta;
    versions: DocVersionsResponse | null;
    versionsError: string | null;
    versionsMismatch: boolean;
    graphMismatch: boolean;
    consistencyMismatch: boolean;
    relatedDocs: RelatedDoc[];
    contradictions: DocContradiction[];
    serverJob: DocJobReceipt | null;
}

type Poller = {
    docId: string;
    jobId: string;
    controller: AbortController;
    timerId?: ReturnType<typeof setTimeout>;
};

function requestSignal(owner: AbortSignal) {
    return typeof AbortSignal.any === 'function' && typeof AbortSignal.timeout === 'function'
        ? AbortSignal.any([owner, AbortSignal.timeout(30000)]) : owner;
}

function isMissing(error: unknown) {
    return error === 404 || (error as { status?: number })?.status === 404;
}

function relatedTo(id: string, graph?: GraphData): RelatedDoc[] {
    const titles = new Map(graph?.nodes?.map(n => [n.id, n.title ?? n.id]));
    const raw = (graph?.edges ?? []).filter(e => e.source === id || e.target === id).map(e => {
        const other = e.source === id ? e.target : e.source;
        return { doc_id: other, title: titles.get(other) ?? other,
            type: e.type ?? 'related_to', confidence: e.confidence };
    });
    return aggregateRelatedDocs(raw, id);
}

function conflicts(id: string, report?: ConsistencyReport): DocContradiction[] {
    if (report?.publish_confirmed !== true || !['completed', 'partial', 'failed', 'no_candidates'].includes(report.run_status ?? '')
        || !Array.isArray(report.effective_contradictions)) return [];
    return report.effective_contradictions.filter(c => c.doc_a === id || c.doc_b === id)
        .map(c => ({ ...c, confidence: Number.isFinite(c.confidence) ? c.confidence : undefined }));
}

const progress = { PREPARED: 0, SCHEDULED: 0, RUNNING: 1, ROLLBACKING: 2, COMMITTED: 3, ROLLED_BACK: 3 };

function mergeJobs(candidates: (DocJobReceipt | null | undefined)[]) {
    const grouped = new Map<string, DocJobReceipt>();
    for (const job of candidates) {
        if (!job) continue;
        const previous = grouped.get(job.job_id);
        if (!previous || progress[job.state] >= progress[previous.state]) grouped.set(job.job_id, job);
    }
    return grouped;
}

function sequence(job: DocJobReceipt) {
    return Number(/^j([0-9]{12})_/.exec(job.job_id)?.[1] ?? 0);
}

function withStatus(job: DocJobReceipt, receipt: JobStatusResponse): DocJobReceipt {
    return { ...job, state: receipt.state, error_code: receipt.error_code, generation_id: receipt.generation_id,
        target_doc_version_id: receipt.target_doc_version_id ?? job.target_doc_version_id,
        target_compile_id: receipt.target_compile_id ?? job.target_compile_id };
}

async function resolveServerJob(doc: DocMeta, versions: DocVersionsResponse | null,
                                signal: AbortSignal, stopped: Set<string>,
                                pollingId: string | undefined, polled: DocJobReceipt | null) {
    const jobs = [...mergeJobs([doc.latest_job, versions?.latest_job]).values()]
        .filter(j => j.doc_id === doc.id && !stopped.has(j.job_id));
    if (jobs.length < 2) return jobs[0] ?? null;
    if (sequence(jobs[0]) !== sequence(jobs[1])) return jobs.sort((a, b) => sequence(b) - sequence(a))[0];
    // Legacy IDs carry no order. Prefer a verified live job, then the newest confirmed generation.
    const confirmed = await Promise.all(jobs.map(async job => {
        // The owner already has a single-flight status request. Reuse its last result.
        if (pollingId === job.job_id) return polled?.job_id === pollingId ? polled : job;
        try {
            const receipt = await fetchJobStatus(job.job_id, requestSignal(signal));
            if (receipt.job_id !== job.job_id || receipt.doc_id !== doc.id) return null;
            return mergeJobs([job, withStatus(job, receipt)]).get(job.job_id);
        } catch (error) {
            if (isMissing(error)) {
                if (!signal.aborted) stopped.add(job.job_id);
                return null;
            }
            return job;
        }
    }));
    return confirmed.filter((j): j is DocJobReceipt => !!j).sort((a, b) =>
        Number(jobPending(b)) - Number(jobPending(a))
        || parseGen(b.generation_id ?? b.base_generation_id) - parseGen(a.generation_id ?? a.base_generation_id)
    )[0] ?? null;
}

export default function DocDetailPage() {
    const docId = useParams<{ id: string }>()?.id ?? '';
    return <Detail key={docId} docId={docId} />;
}

function Detail({ docId }: { docId: string }) {
    const [view, setView] = useState<View | 'missing' | 'error' | null>(null);
    const [submitting, setSubmitting] = useState(false);
    const [localTrackedJob, setLocalTrackedJob] = useState<DocJobReceipt | null>(null);
    const [effectiveJob, setEffectiveJob] = useState<DocJobReceipt | null>(null);
    const [polling, setPolling] = useState(false);
    const [message, setMessage] = useState<string | null>(null);
    const loadSeqRef = useRef(0);
    const submitSeqRef = useRef(0);
    const submitInFlightRef = useRef(false);
    const activeDocIdRef = useRef(docId);
    const localTrackedJobRef = useRef<DocJobReceipt | null>(null);
    const activePollerRef = useRef<Poller | null>(null);
    const stoppedJobIdsRef = useRef(new Set<string>());
    const actions = useRef<{ retry: () => void; replace: (file: File) => void } | null>(null);

    useEffect(() => {
        if (!docId) return;
        const targetDocId = docId;
        activeDocIdRef.current = targetDocId;
        let mounted = true;
        let controller: AbortController | undefined;
        let current: View | null = null;
        let polled: DocJobReceipt | null = null;
        let effective: DocJobReceipt | null = null;
        const stopped = stoppedJobIdsRef.current;
        const active = () => mounted && activeDocIdRef.current === targetDocId;

        function clearLocalTrackedJobIfOwner(ownerJobId: string) {
            if (localTrackedJobRef.current?.job_id !== ownerJobId) return;
            localTrackedJobRef.current = null;
            setLocalTrackedJob(null);
        }

        function stopJobPollerIfOwner(ownerDocId: string, ownerJobId: string) {
            const owner = activePollerRef.current;
            if (!owner || owner.docId !== ownerDocId || owner.jobId !== ownerJobId) return;
            clearTimeout(owner.timerId);
            owner.controller.abort();
            activePollerRef.current = null;
            polled = null;
            setPolling(false);
        }

        function reconcile() {
            const local = localTrackedJobRef.current;
            const server = current?.serverJob;
            const groups = mergeJobs([server, local, polled]);
            const chosen = local ?? (server && !stopped.has(server.job_id) ? server : polled);
            effective = chosen ? groups.get(chosen.job_id) ?? null : null;
            setEffectiveJob(effective);
            const target = local ?? (jobPending(effective) ? effective : null);
            if (!target || stopped.has(target.job_id)) return;
            const owner = activePollerRef.current;
            if (owner?.jobId === target.job_id && owner.docId === targetDocId) return;
            if (owner) {
                stopJobPollerIfOwner(owner.docId, owner.jobId);
                clearLocalTrackedJobIfOwner(owner.jobId);
            }
            const next = { docId: targetDocId, jobId: target.job_id, controller: new AbortController() };
            activePollerRef.current = next;
            setPolling(true);
            void poll(next, target);
        }

        async function loadGroup(): Promise<View | 'missing' | null> {
            const seq = ++loadSeqRef.current;
            controller?.abort();
            controller = new AbortController();
            const signal = controller.signal;
            const valid = () => active() && seq === loadSeqRef.current && !signal.aborted;
            for (let pass = 0; pass < 2; pass++) {
                const request = requestSignal(signal);
                const [d, v, g, c] = await Promise.allSettled([
                    fetchDocDetail(targetDocId, request), fetchDocVersions(targetDocId, request),
                    fetchGraph(request), fetchConsistency(request),
                ]);
                if (!valid()) return null;
                if (d.status === 'rejected' || d.value?.id !== targetDocId) {
                    const missing = d.status === 'rejected' && isMissing(d.reason);
                    current = null;
                    setView(missing ? 'missing' : 'error');
                    return missing ? 'missing' : null;
                }
                const doc = d.value;
                const gen = doc.generation_id;
                const graph = g.status === 'fulfilled' ? g.value : undefined;
                const report = c.status === 'fulfilled' ? c.value : undefined;
                const graphMismatch = !!gen && g.status === 'fulfilled' && graph?.generation_id !== gen;
                const consistencyMismatch = !!gen && c.status === 'fulfilled' && report?.generation_id !== gen;
                const unavailable = v.status === 'rejected' && !isMissing(v.reason);
                const versionsMismatch = v.status === 'fulfilled'
                    ? !gen || v.value?.doc_id !== targetDocId || v.value.generation_id !== gen
                        || doc.doc_version_id !== v.value.current_doc_version_id
                        || (doc.compile_id ?? null) !== (v.value.current_compile_id ?? null)
                    : !!gen && !unavailable;
                const versions = !versionsMismatch && v.status === 'fulfilled' ? v.value : null;
                const serverJob = await resolveServerJob(doc, versions, signal, stopped,
                    activePollerRef.current?.jobId, polled);
                if (!valid()) return null;
                current = {
                    doc, versions, serverJob, graphMismatch, consistencyMismatch, versionsMismatch,
                    versionsError: unavailable ? '版本历史加载失败，请重试' : null,
                    relatedDocs: graphMismatch ? [] : relatedTo(targetDocId, graph),
                    contradictions: consistencyMismatch ? [] : conflicts(targetDocId, report),
                };
                setView(current);
                if (!pass && (graphMismatch || consistencyMismatch || versionsMismatch)) continue;
                reconcile();
                return current;
            }
            return null;
        }

        async function poll(owner: Poller, source: DocJobReceipt) {
            const owns = () => active() && activePollerRef.current === owner && !owner.controller.signal.aborted;
            const id = owner.jobId;
            function finish(failure?: string) {
                if (!owns()) return;
                stopped.add(id);
                stopJobPollerIfOwner(targetDocId, id);
                clearLocalTrackedJobIfOwner(id);
                if (failure) setMessage(failure);
                reconcile();
            }
            try {
                const receipt = await fetchJobStatus(id, requestSignal(owner.controller.signal));
                if (!owns() || receipt.job_id !== id || receipt.doc_id !== targetDocId) return;
                polled = withStatus(source, receipt);
                reconcile();
                if (jobPending(receipt)) return;
                const applied = await loadGroup();
                if (!owns() || !applied) return;
                if (applied === 'missing') return finish();
                if (receipt.state === 'COMMITTED') {
                    if (!applied.versionsMismatch && parseGen(applied.doc.generation_id) >= parseGen(receipt.generation_id)) {
                        finish();
                    }
                } else if (applied.serverJob?.job_id !== id || !jobPending(applied.serverJob)) {
                    finish(getCompileErrorMessage(receipt.error_code));
                }
            } catch (error) {
                if (isMissing(error)) finish();
            } finally {
                if (owns()) owner.timerId = setTimeout(() => void poll(owner, source), 3000);
            }
        }

        async function replace(file: File) {
            if (!active() || !current?.versions || submitInFlightRef.current || localTrackedJobRef.current
                || activePollerRef.current || (effective && jobPending(effective) && !stopped.has(effective.job_id))) return;
            const mySeq = ++submitSeqRef.current;
            submitInFlightRef.current = true;
            setSubmitting(true);
            setMessage(null);
            try {
                const result = await uploadDocVersion(targetDocId, file);
                if (!active() || mySeq !== submitSeqRef.current || result.doc_id !== targetDocId
                    || !result.job_id || hasOtherOwner(result.job_id)) return;
                loadSeqRef.current++;
                controller?.abort();
                const job: DocJobReceipt = {
                    job_id: result.job_id, doc_id: targetDocId, kind: 'new_version', state: 'PREPARED',
                    base_generation_id: result.base_generation_id, generation_id: null, error_code: null,
                    target_doc_version_id: result.target_doc_version_id, target_compile_id: result.target_compile_id,
                };
                localTrackedJobRef.current = job;
                setLocalTrackedJob(job);
                reconcile();
            } catch (error) {
                if (active() && mySeq === submitSeqRef.current) {
                    setMessage(getUserFacingErrorMessage(error, '换版请求失败，请重试'));
                }
            } finally {
                if (active() && mySeq === submitSeqRef.current) {
                    submitInFlightRef.current = false;
                    setSubmitting(false);
                }
            }
        }

        function hasOtherOwner(id: string) {
            const job = localTrackedJobRef.current;
            return job && job.job_id !== id;
        }

        function resetForDocChange() {
            mounted = false;
            activeDocIdRef.current = '';
            submitSeqRef.current++;
            loadSeqRef.current++;
            controller?.abort();
            const owner = activePollerRef.current;
            if (owner) {
                clearTimeout(owner.timerId);
                owner.controller.abort();
            }
            activePollerRef.current = null;
            localTrackedJobRef.current = null;
            submitInFlightRef.current = false;
            stopped.clear();
            actions.current = null;
        }

        actions.current = { retry: loadGroup, replace };
        void loadGroup();
        return resetForDocChange;
    }, [docId]);

    const retry = () => actions.current?.retry();
    if (view === 'error') return (
        <div role="alert" className="mx-auto max-w-4xl p-8 text-danger-ink">
            文档详情加载失败，请稍后重试。<button type="button" onClick={retry}>重试</button>
        </div>
    );
    if (view === 'missing') return <DocHub doc={{ id: docId }} relatedDocs={[]} contradictions={[]} notFound />;
    if (!view) {
        return (
            <div className="mx-auto max-w-4xl px-6 py-10">
                <Card className="mb-4 p-6">
                    <Skeleton className="h-7 w-2/3" />
                    <Skeleton className="mt-3 h-3 w-40" />
                    <SkeletonText lines={3} className="mt-5" />
                </Card>
                <Card className="p-5">
                    <Skeleton className="h-4 w-24" />
                    <SkeletonText lines={2} className="mt-3" />
                </Card>
            </div>
        );
    }

    return (
        <DocHub {...view} effectiveJob={effectiveJob} message={message}
            writeBusy={submitting || !!localTrackedJob || polling || jobPending(effectiveJob)}
            mismatch={view.graphMismatch || view.consistencyMismatch || view.versionsMismatch}
            onRetry={retry} onReplace={file => actions.current?.replace(file)} />
    );
}
