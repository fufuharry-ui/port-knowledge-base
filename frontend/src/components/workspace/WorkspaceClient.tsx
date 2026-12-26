'use client';

import { memo, useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import Link from 'next/link';
import Markdown from 'react-markdown';
import { ArrowUp, BookOpen, CircleStop, Layers, X } from 'lucide-react';
import ThoughtTrace from '@/components/ThoughtTrace';
import { ApiError, type WorkspaceContext, type WorkspaceRef, type WorkspaceTurnRequest } from '@/lib/api';
import { streamWorkspaceTurn, type WorkspaceResult } from '@/lib/workspace-stream';
import ComponentCatalog, { trustLabels } from './ComponentCatalog';

type Turn = WorkspaceResult & { question: string };
type Thought = { step: number; message: string; timestamp: number };
type Mode = NonNullable<WorkspaceContext['mode_hint']>;
const modes: Record<Mode, string> = { auto: '自动', direct: '直接查证', qa: '问答', compare: '对比' };
const notices: Record<string, string> = {
    doc_missing: '文档已不存在', doc_not_searchable: '文档暂不可检索',
    version_changed: '文档已换版，本轮采用当前版次', compile_changed: '编译号已变化，本轮采用当前编译结果',
    compare_target_invalid_or_insufficient: '有效对比文档不足两篇',
    focus_doc_body_unavailable: '指定文档的正文不可用',
};
const field = 'w-full rounded-lg border border-line-strong bg-surface px-3 py-2 text-sm';
const link = 'text-xs font-medium text-accent hover:underline';

type TableBlock = {
    header: string[];
    align: ('left' | 'center' | 'right')[];
    rows: string[][];
};

function tableCells(line: string, requirePipe = true) {
    const cells: string[] = [];
    let cell = '';
    for (let i = 0; i < line.length; i++) {
        if (line[i] === '\\' && i + 1 < line.length) {
            // Consume escapes in pairs, leaving non-pipe escapes for Markdown.
            if (line[i + 1] !== '|') cell += '\\';
            cell += line[++i];
        } else if (line[i] === '|') {
            cells.push(cell.trim());
            cell = '';
        } else {
            cell += line[i];
        }
    }
    if (requirePipe && !cells.length) return null;
    cells.push(cell.trim());
    if (!cells[0]) cells.shift();
    if (!cells[cells.length - 1]) cells.pop();
    return cells.length ? cells : null;
}

const fenceMarker = /^ {0,3}(?:[-+*]\s+|\d+[.)]\s+)?(`{3,}|~{3,})/;

function answerBlocks(text: string) {
    const blocks: (string | TableBlock)[] = [];
    const lines = text.split(/\r\n?|\n/);
    let start = 0, fence = '';
    for (let i = 0; i + 2 < lines.length; i++) {
        const marker = lines[i].match(fenceMarker)?.[1];
        if (fence) {
            if (marker?.startsWith(fence) && lines[i].trim() === marker) fence = '';
            continue;
        }
        if (marker) {
            fence = marker;
            continue;
        }
        if (!lines[i].includes('|') || /^(?: {4}| {0,3}\t)/.test(lines[i])) continue;
        const header = tableCells(lines[i]);
        const separators = tableCells(lines[i + 1], false);
        if (!header || !separators || header.length !== separators.length ||
            !separators.every(s => /^:?-{3,}:?$/.test(s))) continue;

        const rows: string[][] = [];
        let end = i + 2;
        while (end < lines.length && !fenceMarker.test(lines[end])) {
            const row = tableCells(lines[end]);
            if (!row) break;
            rows.push(row);
            end++;
        }
        if (!rows.length) continue;
        if (start < i) blocks.push(lines.slice(start, i).join('\n'));
        blocks.push({
            header, rows,
            align: separators.map(s => !s.endsWith(':') ? 'left' : s.startsWith(':') ? 'center' : 'right'),
        });
        start = end;
        i = end - 1;
    }
    if (start < lines.length) blocks.push(lines.slice(start).join('\n'));
    return blocks;
}

const Answer = memo(function Answer({ text, pending = false }: { text: string; pending?: boolean }) {
    const markdown = (value: string, key?: number) => (
        <Markdown key={key} skipHtml disallowedElements={['img']} components={{
            img: () => null,
            a: ({ href, children }) => !pending && href && /^https?:\/\/[^\s\\]+$/i.test(href)
                ? <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent underline">{children}</a>
                : <span>{children}</span>,
        }}>{value}</Markdown>
    );

    return (
        <div className="space-y-3 break-words text-sm leading-7 text-ink [&_ol]:list-decimal [&_ol]:pl-5 [&_pre]:overflow-auto [&_ul]:list-disc [&_ul]:pl-5">
            {answerBlocks(text).map((block, i) => typeof block === 'string' ? markdown(block, i) : (
                <div key={i} className="overflow-x-auto rounded-lg border border-line">
                    <table className="w-full text-xs leading-6 [&_td]:min-w-24 [&_td]:px-3 [&_td]:py-2 [&_td]:align-top">
                        <thead className="bg-subtle"><tr>
                            {block.header.map((cell, col) => (
                                <th key={col} scope="col" className="px-3 py-2 font-semibold" style={{ textAlign: block.align[col] }}>
                                    {markdown(cell)}
                                </th>
                            ))}
                        </tr></thead>
                        <tbody>{block.rows.map((row, r) => (
                            <tr key={r} className="border-t border-line">
                                {block.align.map((textAlign, col) => (
                                    <td key={col} style={{ textAlign }}>{markdown(row[col] ?? '')}</td>
                                ))}
                            </tr>
                        ))}</tbody>
                    </table>
                </div>
            ))}
        </div>
    );
});

function bindContext(focus: WorkspaceRef | null, term: string, compare: WorkspaceRef[], mode: Mode): WorkspaceContext {
    return {
        mode_hint: mode, doc_id: focus?.doc_id, doc_version_id: focus?.doc_version_id ?? undefined,
        compile_id: focus?.compile_id ?? undefined, term: term.trim() || undefined,
        compare_doc_ids: compare.map(d => d.doc_id),
        compare_versions: Object.fromEntries(compare.filter(d => d.doc_version_id).map(d => [d.doc_id, d.doc_version_id!])),
        compare_compile_ids: Object.fromEntries(compare.filter(d => d.compile_id).map(d => [d.doc_id, d.compile_id!])),
    };
}

function fromUrl(key: string) {
    const params = new URLSearchParams(key);
    const id = params.get('doc');
    const focus = id ? { doc_id: id, doc_version_id: params.get('ver'), compile_id: params.get('cid') } : null;
    const term = params.get('term') ?? '';
    const question = params.get('q')?.trim() || (focus ? '查看文档属性' : term ? '查看本体定义' : '');
    return { focus, term, question };
}

export default function WorkspaceClient() {
    const key = useSearchParams().toString();
    const [focus, setFocus] = useState<WorkspaceRef | null>(null);
    const [term, setTerm] = useState('');
    const [compare, setCompare] = useState<WorkspaceRef[]>([]);
    const [mode, setMode] = useState<Mode>('auto');
    const [docInput, setDocInput] = useState('');
    const [question, setQuestion] = useState('');
    const [turns, setTurns] = useState<Turn[]>([]);
    const [pending, setPending] = useState('');
    const [draft, setDraft] = useState('');
    const [thoughts, setThoughts] = useState<Thought[]>([]);
    const [error, setError] = useState('');
    const lastRequest = useRef<WorkspaceTurnRequest | null>(null);
    const pendingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const requestSeqRef = useRef(0);
    const activeAbortRef = useRef<AbortController | null>(null);

    const cancelPendingAndActive = useCallback(() => {
        if (pendingTimerRef.current !== null) clearTimeout(pendingTimerRef.current);
        pendingTimerRef.current = null;
        requestSeqRef.current++;
        activeAbortRef.current?.abort();
        activeAbortRef.current = null;
    }, []);

    const submit = useCallback(async (req: WorkspaceTurnRequest) => {
        cancelPendingAndActive();
        const seq = requestSeqRef.current;
        const controller = new AbortController();
        activeAbortRef.current = controller;
        lastRequest.current = req;
        setPending(req.query);
        setError('');
        setThoughts([]);
        setDraft('');
        setQuestion('');
        try {
            const result = await streamWorkspaceTurn(req, controller.signal, frame => {
                if (seq !== requestSeqRef.current) return;
                if (frame.type === 'thought') setThoughts(old => [...old, { ...frame, timestamp: Date.now() }]);
                else setDraft(old => old + frame.text);
            });
            if (seq !== requestSeqRef.current || controller.signal.aborted) return;
            setTurns(old => [...old, { ...result, question: req.query }]);
        } catch (err) {
            if (seq === requestSeqRef.current && !controller.signal.aborted) {
                setError(err instanceof ApiError && err.status === 503 ? '知识库暂不可用，请等待恢复。' :
                    '本轮未完成或来源校验失败，已丢弃本轮结果。');
            }
        } finally {
            if (seq === requestSeqRef.current) {
                activeAbortRef.current = null;
                setPending('');
                setDraft('');
                setThoughts([]);
            }
        }
    }, [cancelPendingAndActive]);

    useEffect(() => {
        cancelPendingAndActive();
        const next = fromUrl(key);
        setFocus(next.focus);
        setTerm(next.term);
        setMode('auto');
        setCompare([]);
        setDocInput('');
        setQuestion('');
        setError('');
        setPending('');
        setTurns([]);
        lastRequest.current = null;
        if (next.question) {
            const seq = requestSeqRef.current;
            pendingTimerRef.current = setTimeout(() => {
                if (seq === requestSeqRef.current) void submit({
                    query: next.question, context: bindContext(next.focus, next.term, [], 'auto'),
                });
            }, 0);
        }
        return cancelPendingAndActive;
    }, [key, submit, cancelPendingAndActive]);

    useEffect(() => () => { cancelPendingAndActive(); }, [cancelPendingAndActive]);

    function ask(value: string, hint = mode) {
        const query = value.trim();
        if (!query) return;
        const history = turns.slice(-10).flatMap(t => [
            { role: 'user' as const, content: t.question },
            { role: 'assistant' as const, content: t.text },
        ]).filter(row => row.content);
        void submit({ query, history, context: bindContext(focus, term, compare, hint) });
    }

    function add(doc: WorkspaceRef) {
        setCompare(old => old.length >= 4 || old.some(d => d.doc_id === doc.doc_id) ? old : [...old, doc]);
    }
    function select(doc: WorkspaceRef) {
        setFocus(doc);
        setTerm('');
        setCompare([]);
        setMode('auto');
    }
    function selectTerm(value: string) {
        setTerm(value);
        setFocus(null);
        setCompare([]);
        setMode('auto');
    }
    const latest = turns.at(-1)?.meta;
    const typed = { doc_id: docInput.trim(), doc_version_id: null, compile_id: null };
    const shortcuts = focus ? ['文档属性', '版本历史', '总结正文要点'] :
        term ? ['查看本体定义', '查看实体上下游'] : ['查看稽核状态', '比较不同文档的核心要求'];

    return (
        <div className="mx-auto max-w-6xl px-4 py-7 sm:px-6">
            <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
                <h1 className="text-2xl font-bold tracking-tight">智能工作台</h1>
                <Link href="/wiki" className="flex items-center gap-2 text-sm text-accent"><BookOpen size={16} />浏览知识库</Link>
            </div>
            <div className="grid items-start gap-5 lg:grid-cols-[270px_minmax(0,1fr)]">
                <aside className="space-y-4 rounded-xl border border-line bg-surface p-5 shadow-card lg:sticky lg:top-20">
                    <h2 className="flex items-center gap-2 font-semibold"><Layers size={16} />查证范围</h2>
                    {focus && <div className="space-y-2 rounded-lg bg-accent-soft p-3 text-sm text-accent-ink">
                        <div className="flex items-center justify-between gap-2">
                            <span className="break-all">{focus.doc_id} {focus.doc_version_id} {focus.compile_id}</span>
                            <button aria-label="取消聚焦" onClick={() => setFocus(null)}><X size={15} /></button>
                        </div>
                        <button className={link} onClick={() => add(focus)}>加入对比</button>
                    </div>}
                    <div className="space-y-2">
                        <label className="text-xs text-ink-2" htmlFor="doc">文档编号</label>
                        <input id="doc" maxLength={128} value={docInput} onChange={e => setDocInput(e.target.value)} className={field} placeholder="输入编号或从来源选择" />
                        <div className="flex gap-4">
                            <button disabled={!typed.doc_id} className={link} onClick={() => { select(typed); setDocInput(''); }}>聚焦文档</button>
                            <button disabled={!typed.doc_id || compare.length >= 4} className={link} onClick={() => { add(typed); setDocInput(''); }}>加入对比</button>
                        </div>
                    </div>
                    <div className="space-y-2 text-xs text-ink-2">
                        <p>对比清单 · {compare.length} / 4</p>
                        {compare.map(d => <div key={d.doc_id} className="flex items-center justify-between gap-2 rounded-md bg-subtle p-2">
                            <span className="break-all">{d.doc_id} {d.doc_version_id} {d.compile_id}</span>
                            <button aria-label={'移除 ' + d.doc_id} onClick={() => setCompare(old => old.filter(r => r.doc_id !== d.doc_id))}><X size={14} /></button>
                        </div>)}
                        {compare.length > 0 && <button className={link} onClick={() => ask('比较所选文档的主要差异', 'compare')}>对比所选文档</button>}
                    </div>
                    <label className="block space-y-2 text-xs text-ink-2">
                        <span>本体术语</span>
                        <input value={term} onChange={e => setTerm(e.target.value)} maxLength={120} className={field} placeholder="例如港口自动化" />
                    </label>
                </aside>
                <section className="min-w-0 space-y-4">
                    {!turns.length && !pending && (
                        <div className="rounded-xl border border-line bg-surface px-6 py-10">
                            <h2 className="text-xl font-semibold">想查证什么？</h2>
                            <p className="mt-2 text-sm leading-6 text-ink-2">直接查询版本、术语和稽核状态，或围绕原文提问。需要跨文档比较时，可指定最多四篇文档。</p>
                        </div>
                    )}
                    {turns.map((turn, i) => (
                        <article key={turn.meta.turn_id + i} className="space-y-4 rounded-xl border border-line bg-surface p-5 shadow-card">
                            <div className="flex flex-wrap justify-between gap-2">
                                <h2 className="break-words font-semibold">{turn.question}</h2>
                                <span className="text-xs text-ink-2">{turn.route.level} · {turn.meta.generation_id ?? '兼容模式'}</span>
                            </div>
                            {latest && turn.meta.generation_id !== latest.generation_id &&
                                <p className="text-xs text-warning-ink">历史轮次，知识库已更新，引用版本可能已变化。</p>}
                            {turn.route.notices.map((n, idx) => <p key={idx} className="text-sm text-warning-ink">
                                {n.doc_id} {notices[n.code] ?? '查证范围已调整'}
                            </p>)}
                            {turn.components.map(item => <ComponentCatalog key={item.component} item={item}
                                onFocus={select} onCompare={add} onTerm={selectTerm} />)}
                            {turn.text && <>
                                {turn.route.level !== 'L0' && <p className="text-xs text-ink-2">{trustLabels.llm_analysis}</p>}
                                <Answer text={turn.text} />
                            </>}
                            {turn.source.evidence_status === 'no_candidates' && <p>未找到可用正文，请调整查证范围。</p>}
                            {turn.source.evidence_status === 'empty_response' && <p>本轮未生成回答。</p>}
                            {turn.source.evidence_status === 'insufficient_evidence' && <p className="text-warning-ink">证据不足，以下文档仅供参考。</p>}
                            {turn.source.sources.map((doc, idx) => <div key={doc.doc_id} className="flex flex-wrap items-center gap-3 border-t border-line pt-3 text-xs">
                                <Link href={`/wiki/${encodeURIComponent(doc.doc_id)}`} className="mr-auto break-all text-ink-2 hover:underline">
                                    [{idx + 1}] {doc.title} {doc.doc_version_id} {doc.compile_id}
                                </Link>
                                <button className={link} onClick={() => select(doc)}>聚焦文档</button>
                                <button className={link} onClick={() => add(doc)}>加入对比</button>
                            </div>)}
                        </article>
                    ))}
                    {pending && <section aria-live="polite" className="rounded-xl border border-line bg-surface p-5">
                        <h2 className="font-semibold">{pending}</h2>
                        <ThoughtTrace thoughts={thoughts} isStreaming />
                        <p className="text-xs text-ink-2">正在查证，结果待校验</p>
                        {draft && <Answer text={draft} pending />}
                    </section>}
                    {error && <div role="alert" className="rounded-lg bg-warning-soft p-4 text-sm text-warning-ink">
                        {error} <button className="underline" onClick={() => lastRequest.current && void submit(lastRequest.current)}>重试</button>
                    </div>}
                    <form className="sticky bottom-3 space-y-3 rounded-xl border border-line-strong bg-surface p-4 shadow-md"
                        onSubmit={e => { e.preventDefault(); ask(question); }}>
                        <div className="flex flex-wrap gap-3">
                            {shortcuts.map(q => <button key={q} type="button" className={link} onClick={() => ask(q)}>{q}</button>)}
                        </div>
                        <textarea aria-label="查证问题" maxLength={4000} rows={3} value={question} onChange={e => setQuestion(e.target.value)}
                            className="w-full resize-y rounded-md p-1 text-sm" placeholder="输入问题，按 Ctrl + Enter 发送"
                            onKeyDown={e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); ask(question); } }} />
                        <div className="flex items-center gap-3">
                            <select className="mr-auto rounded-md bg-subtle px-3 py-2 text-sm" aria-label="查证模式" value={mode}
                                onChange={e => setMode(e.target.value as Mode)}>
                                {Object.entries(modes).map(([k, name]) => <option key={k} value={k}>{name}</option>)}
                            </select>
                            {pending && <button type="button" className="flex items-center gap-1 text-sm" onClick={() => {
                                cancelPendingAndActive(); setPending(''); setDraft(''); setThoughts([]); setError('已停止本轮查证。');
                            }}><CircleStop size={16} />停止</button>}
                            <button type="submit" disabled={!question.trim()}
                                className="flex items-center gap-1 rounded-lg bg-accent px-4 py-2 text-sm text-white disabled:opacity-50">
                                发送 <ArrowUp size={15} />
                            </button>
                        </div>
                    </form>
                </section>
            </div>
        </div>
    );
}
