'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { ArrowRight, ArrowUpRight, FileText, RefreshCw, Sparkles } from 'lucide-react';
import { flows } from '@/components/NavBar';
import { ApiError, fetchWorkspaceOverview, workspaceHref, type WorkspaceOverviewData } from '@/lib/api';
import { validOverview } from '@/lib/workspace-stream';

const descriptions = ['上传文档，跟踪编译与稽核结果', '核对原文、比较文档并查看来源', '沿图谱和本体追踪术语之间的关系'];

export default function HomePage() {
    const [data, setData] = useState<WorkspaceOverviewData>();
    const [retry, setRetry] = useState(0);
    const [message, setMessage] = useState('正在读取知识库…');

    useEffect(() => {
        const controller = new AbortController();
        setMessage('正在读取知识库…');
        setData(undefined);
        fetchWorkspaceOverview(controller.signal).then(value => {
            if (controller.signal.aborted) return;
            if (!validOverview(value)) throw new Error();
            if (value.service_mode !== 'ready') setMessage('知识库等待恢复，暂时无法查证。');
            else setData(value);
        }).catch(error => {
            if (!controller.signal.aborted) setMessage(error instanceof ApiError && error.code === 'recovery_required'
                ? '知识库等待恢复，暂时无法查证。' : '暂时无法读取知识库概况。');
        });
        return () => controller.abort();
    }, [retry]);

    return (
        <div className="mx-auto max-w-6xl space-y-6 px-4 py-8 sm:px-6 sm:py-12">
            <div className="flex flex-wrap items-end justify-between gap-5">
                <div>
                    <p className="mb-2 text-xs font-semibold tracking-widest text-accent">港口知识库</p>
                    <h1 className="text-3xl font-bold tracking-tight text-ink">我的工作台</h1>
                </div>
                <div className="flex items-center gap-3 text-sm font-medium">
                    <Link href="/wiki" className="rounded-lg border border-line-strong bg-surface px-4 py-2 text-ink hover:bg-hover">进入知识库</Link>
                    <Link href="/workspace" className="flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-white hover:bg-accent-hover">
                        <Sparkles size={16} /> 智能工作台
                    </Link>
                </div>
            </div>
            <section aria-label="知识库状态" className="flex items-center justify-between gap-3 rounded-xl border border-line bg-surface px-5 py-4 text-sm">
                <div role="status" className="flex flex-wrap items-center gap-x-6 gap-y-2 text-ink-2">
                    {data ? <>
                        <span>知识库 · {data.generation_id ?? '兼容模式'}</span>
                        <span>文档 <b className="text-ink">{data.total_docs}</b> 篇</span>
                        <span>可检索 <b className="text-ink">{data.searchable_doc_count}</b> 篇</span>
                        {data.status_counts && data.status_counts.pending > 0 &&
                            <Link href="/wiki?status=pending" className="rounded-md bg-warning-soft px-2 py-1 text-warning-ink hover:underline">
                                编译中 / 待编译 {data.status_counts.pending} 篇
                            </Link>}
                        {data.status_counts && data.status_counts.error > 0 &&
                            <Link href="/wiki?status=error" className="rounded-md bg-danger-soft px-2 py-1 font-semibold text-danger-ink hover:underline">
                                编译失败 / 历史异常 {data.status_counts.error} 篇
                            </Link>}
                        {data.write_busy !== null && <span>{data.write_busy ? '更新中' : '可用'}</span>}
                        <Link href="/consistency" className={data.audit.clean_verified === true
                            ? 'rounded-md bg-success-soft px-2 py-1 text-success-ink' : 'text-warning-ink'}>
                            {data.audit.clean_verified === true ? '稽核完成 · 未发现冲突' :
                                data.audit.effective_conflicts_count ? '有效冲突 ' + data.audit.effective_conflicts_count + ' 项' :
                                    data.audit.run_status === 'not_run' ? '尚未稽核' : '稽核结果待核实'}
                        </Link>
                    </> : message}
                </div>
                <button aria-label="刷新概况" className="rounded-md p-2 text-ink-2 hover:bg-hover" onClick={() => setRetry(n => n + 1)}>
                    <RefreshCw size={16} />
                </button>
            </section>
            <section className="grid gap-4 md:grid-cols-3" aria-label="工作入口">
                {flows.map(({ name, links }, index) => (
                    <article key={name} className="rounded-xl border border-line bg-surface p-5 shadow-card">
                        <h2 className="mb-1 text-lg font-semibold">{name}</h2>
                        <p className="mb-4 text-xs text-ink-2">{descriptions[index]}</p>
                        {links.map(([href, label, Icon]) => (
                            <Link key={href} href={href} className="group flex items-center gap-3 rounded-lg py-2 text-sm text-ink-2 hover:text-accent">
                                <Icon size={16} className="text-accent" />{label}
                                <ArrowRight size={14} className="ml-auto text-ink-3 group-hover:text-accent" />
                            </Link>
                        ))}
                    </article>
                ))}
            </section>
            <section className="rounded-xl border border-line bg-surface px-5 py-4 shadow-card">
                <div className="mb-3 flex items-center justify-between">
                    <h2 className="font-semibold">近期文档</h2>
                    <Link href="/wiki" className="text-xs text-accent">查看全部</Link>
                </div>
                {data?.recent_docs.length ? data.recent_docs.map(d => (
                    <Link key={d.doc_id} href={workspaceHref({ id: d.doc_id, doc_version_id: d.doc_version_id ?? undefined, compile_id: d.compile_id })}
                        className="flex items-center gap-3 border-t border-line py-3 text-sm hover:text-accent">
                        <FileText size={16} className="shrink-0 text-ink-3" />
                        <div className="min-w-0 flex-1 items-center justify-between gap-4 sm:flex">
                            <div className="truncate">{d.title} <span className="text-xs text-ink-2">{d.doc_version_id} {d.compile_id}</span></div>
                            <span className="shrink-0 text-xs text-ink-2">摄入时间 · {d.ingested_at?.replace('T', ' ').slice(0, 16) || '未记录'}</span>
                        </div>
                        <ArrowUpRight size={15} />
                    </Link>
                )) : <p className="py-4 text-sm text-ink-2">{data ? '暂无文档' : message}</p>}
            </section>
        </div>
    );
}
