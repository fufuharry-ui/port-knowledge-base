'use client';
import React, { useEffect, useRef, useState } from 'react';
import { ShieldCheck, RefreshCw, AlertTriangle, CheckCircle2, Clock, GitCompareArrows } from 'lucide-react';
import { PageHeader } from '@/components/ui/PageHeader';
import { StatTile } from '@/components/ui/StatTile';
import { Card } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import { Skeleton, SkeletonText } from '@/components/ui/Skeleton';
import {
    auditMessage, fetchConsistency, getUserFacingErrorMessage, triggerConsistencyCheck,
    type AuditRun, type ConsistencyReport, type Contradiction,
} from '@/lib/api';

function confirmed(r: AuditRun) {
    return r.persisted === true && r.publish_confirmed === true;
}

function isClean(r: AuditRun) {
    return r.run_status === 'completed' && r.total === 0 && r.conflicts_count === 0 &&
        Array.isArray(r.contradictions) && r.contradictions.length === 0 && confirmed(r) &&
        r.input_current === true && (r.candidates_total ?? 0) > 0 && r.judged_count === r.candidates_total &&
        r.failed_count === 0 && r.pending_count === 0;
}

function Conflicts({ items }: { items: Contradiction[] }) {
    return items.map((c, index) => (
        <div key={index} className="mt-3 rounded-lg border border-danger/20 bg-danger-soft px-4 py-3 text-[13px]">
            <div className="mb-2 flex flex-wrap items-center gap-2">
                <code>{c.doc_a}</code> ↔ <code>{c.doc_b}</code>
                {typeof c.confidence === 'number' && Number.isFinite(c.confidence) &&
                    <span className="ml-auto text-xs text-ink-3">置信度 {c.confidence.toFixed(2)}</span>}
            </div>
            <p><strong>冲突点</strong>　<span>{c.conflict_point}</span></p>
            {c.reasoning_chain && <p className="mt-1 text-xs leading-6 text-ink-3">{c.reasoning_chain}</p>}
        </div>
    ));
}

function History({ history }: { history: ConsistencyReport['last_complete_report'] }) {
    if (!history) return null;
    return (
        <Card className="mt-5 p-5 text-sm">
            {history.available === false ? <p>历史完整报告不可用，档案缺失或校验未通过</p> : (
                <>
                    <h2 className="font-semibold">历史完整报告</h2>
                    <p className="mt-2 text-xs text-ink-3">
                        {history.last_updated?.slice(0, 16).replace('T', ' ')} · {history.run_id} ·
                        已判定 {history.judged_count} 对，检出 {history.total} 处矛盾
                    </p>
                    {history.input_current === false && <p>知识库已更新，历史结果仅供参考</p>}
                    {history.input_current == null && <p>历史报告时效未验证</p>}
                    <Conflicts items={history.contradictions ?? []} />
                </>
            )}
        </Card>
    );
}

function Incomplete({ report, checking, retry }: {
    report: ConsistencyReport; checking: boolean; retry: () => void;
}) {
    const partial = report.run_status === 'partial';
    const pending = (report.pair_results ?? []).filter(p => p.outcome === 'pending');
    const failures = report.failed_pairs ?? (report.pair_results ?? []).filter(p =>
        !['pending', 'conflict', 'no_conflict'].includes(p.outcome));
    const canRetry = report.run_id && report.input_current !== false &&
        (failures.some(p => p.retryable) || (report.pending_count ?? 0) > 0);
    return (
        <>
            <h2 className={partial ? 'font-semibold text-warning-ink' : 'font-semibold text-danger-ink'}>
                {partial ? '部分完成' : '稽核失败'}
            </h2>
            <div className="my-3 rounded-lg bg-warning-soft px-4 py-3 text-warning-ink">
                已判定 {report.judged_count}/{report.candidates_total} 对，失败 {report.failed_count} 对，待判 {report.pending_count} 对
            </div>
            {!partial && <p>{auditMessage(report.input_error ?? failures[0]?.error ?? failures[0]?.outcome)}</p>}
            <Conflicts items={report.contradictions ?? []} />
            {(failures.length > 0 || pending.length > 0) && (
                <div className="my-4">
                    <h3 className="mb-2 text-xs font-semibold">失败与待判清单</h3>
                    <ul className="max-h-64 divide-y divide-line overflow-auto text-xs">
                        {[...failures, ...pending].map((p, i) => (
                            <li key={p.pair_key ?? i} className="flex flex-wrap justify-between gap-2 py-2">
                                <code>{p.doc_a} ↔ {p.doc_b}</code>
                                <span>{auditMessage(p.error ?? p.outcome)}</span>
                            </li>
                        ))}
                    </ul>
                </div>
            )}
            {canRetry && <Button disabled={checking} onClick={retry}>仅重试失败项</Button>}
        </>
    );
}

export default function ConsistencyPage() {
    const [report, setReport] = useState<ConsistencyReport | null>(null);
    const [loading, setLoading] = useState(true);
    const [checking, setChecking] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const reqSeqRef = useRef(0);
    const controller = useRef<AbortController | null>(null);
    const submitting = useRef(false);

    useEffect(() => {
        const seq = ++reqSeqRef.current;
        const request = new AbortController();
        controller.current = request;
        fetchConsistency(request.signal).then(result => {
            if (request.signal.aborted || seq !== reqSeqRef.current) return;
            if (!result || result.status === 'error') setError('稽核报告读取失败，请刷新重试');
            else setReport(result);
        }).catch(e => {
            if (!request.signal.aborted && seq === reqSeqRef.current) setError(getUserFacingErrorMessage(e, '稽核报告读取失败，请刷新重试'));
        }).finally(() => {
            if (!request.signal.aborted && seq === reqSeqRef.current) setLoading(false);
        });
        return () => {
            controller.current?.abort();
        };
    }, []);

    const runCheck = async (retry = false) => {
        if (submitting.current) return;
        submitting.current = true;
        const seq = ++reqSeqRef.current;
        controller.current?.abort();
        const request = new AbortController();
        controller.current = request;
        setChecking(true);
        try {
            const options = retry ? { retry_failed_only: true, base_run_id: report?.run_id } : undefined;
            const result = await triggerConsistencyCheck(options, request.signal);
            if (request.signal.aborted || seq !== reqSeqRef.current) return;
            if (!result || result.status === 'error' || !confirmed(result)) {
                setError(auditMessage(result?.error_code ?? result?.persistence_error ?? 'publication_failed'));
                return;
            }
            setError(null);
            setReport(result);
        } catch (e) {
            if (!request.signal.aborted && seq === reqSeqRef.current) setError(getUserFacingErrorMessage(e, '稽核请求未完成，请稍后重试'));
        } finally {
            submitting.current = false;
            if (!request.signal.aborted && seq === reqSeqRef.current) {
                setChecking(false);
                setLoading(false);
            }
        }
    };

    const state = report?.run_status;
    const verified = report && confirmed(report) &&
        ['completed', 'partial', 'failed', 'no_candidates'].includes(state ?? '') ? report : null;
    const clean = !error && verified && verified.disk_state !== 'replaced_unverified' && isClean(verified);
    const incomplete = state === 'partial' || state === 'failed';
    const historical = !!verified && (!!error || verified.disk_state === 'replaced_unverified' || verified.input_current === false);
    const placeholder = loading ? <Skeleton className="h-7 w-16" /> : '—';
    const showCount = verified && state !== 'no_candidates' && state !== 'failed';
    const tone = clean ? 'success' : state === 'partial' ? 'warning'
        : verified && (verified.total > 0 || state === 'failed') ? 'danger' : 'default';

    return (
        <div className="mx-auto max-w-5xl px-6 py-10">
            <PageHeader
                icon={ShieldCheck}
                title="一致性稽核"
                subtitle="比对关联文档对同一事实的描述，核查冲突与未完成的判定"
                className="mb-6"
                action={
                    <Button onClick={() => runCheck()} disabled={checking}>
                        <RefreshCw size={15} className={checking ? 'spin' : undefined} />
                        {checking ? '稽核中…' : '触发稽核'}
                    </Button>
                }
            />
            {error && (
                <div role="alert" className="mb-4 rounded-lg bg-danger-soft px-4 py-3 text-sm text-danger-ink">
                    {error}{historical && '。以下为上次已确认的历史报告。'}
                </div>
            )}
            <section aria-label="稽核统计" className="mb-6 grid grid-cols-2 gap-3 sm:grid-cols-3">
                <StatTile icon={AlertTriangle} label={historical ? '历史矛盾' : '检出矛盾'}
                    value={showCount ? verified.total : placeholder} tone={tone} />
                <StatTile icon={GitCompareArrows} label="稽核候选对" value={verified?.candidates_total ?? placeholder} />
                <StatTile icon={Clock} label="最后稽核" value={verified?.last_updated
                    ? <span className="text-sm">{verified.last_updated.slice(0, 16).replace('T', ' ')}</span>
                    : placeholder} />
            </section>

            {loading && <Card className="p-6"><SkeletonText lines={4} /></Card>}
            {!loading && report && !verified && (
                <Card className="p-5 text-sm">
                    {report.disk_state === 'replaced_unverified' ? '最新写入未确认，暂无已确认报告，请重新稽核'
                        : state === 'not_run' ? '尚未稽核' : state === 'legacy_unverified' ? '旧版报告，尚未验证，请重新稽核'
                        : state === 'corrupt_report' ? '报告损坏，请重新稽核' : '报告未确认，请重新稽核'}
                </Card>
            )}
            {verified && (
                <Card className="p-5 text-sm">
                    {verified.disk_state === 'replaced_unverified' &&
                        <p className="mb-3 text-warning-ink">最新写入未确认，以下为上次已确认的历史报告</p>}
                    {verified.input_current === false && (
                        <p className="mb-3 text-warning-ink">知识库已更新，当前报告为历史结果，请重新稽核</p>
                    )}
                    {verified.input_current == null && <p className="mb-3 text-warning-ink">时效未验证</p>}
                    {state === 'no_candidates' ? <p>无可比材料</p> : incomplete ? (
                        <Incomplete report={verified} checking={checking} retry={() => runCheck(true)} />
                    ) : verified.total > 0 ? (
                        <div data-role="consistency-conflicts">
                            <h2 className="font-semibold text-danger-ink">检出 {verified.total} 处跨文档矛盾</h2>
                            <Conflicts items={verified.contradictions ?? []} />
                        </div>
                    ) : clean ? (
                        <div data-role="consistency-clean" className="py-8 text-center">
                            <CheckCircle2 className="mx-auto mb-3 text-success" size={32} />
                            <p className="font-medium text-success-ink">知识库内一致,未检出矛盾</p>
                            <p className="mt-2 text-xs text-ink-3">已比对 {verified.judged_count} 对候选文档</p>
                        </div>
                    ) : <p>当前无法确认知识库一致，请重新稽核</p>}
                </Card>
            )}
            {verified && incomplete && <History history={verified.last_complete_report} />}
        </div>
    );
}
