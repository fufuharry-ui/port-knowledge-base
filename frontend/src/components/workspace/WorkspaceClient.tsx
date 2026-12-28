'use client';

import { memo, useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import Link from 'next/link';
import Markdown from 'react-markdown';
import { ArrowUp, BookOpen, CircleStop, Layers, X } from 'lucide-react';
import ThoughtTrace from '@/components/ThoughtTrace';
import type { Nodes, Root, PhrasingContent } from 'mdast';
import { ApiError, type WorkspaceContext, type WorkspaceRef, type WorkspaceTurnRequest,
    type WorkspaceEvidenceRequest, type WorkspaceSourceItem, type WorkspaceEvidenceData } from '@/lib/api';
import { streamWorkspaceTurn, toWorkspaceContext as bindContext, type DisplayTurn as Turn, newObservation,
    recordGenerationObservation, observeRoute, auditQualification, beginAuditObservation, finishAuditObservation,
} from '@/lib/workspace-stream';
import { loadSessions, saveSession, deleteSession, newSession, clearSessions, SESSION_KEY,
    type WorkspaceSession, type StorageResult } from '@/lib/workspace-storage';
import { reviewSheet, downloadReviewSheet } from '@/lib/review-sheet';
import EvidenceDrawer from './EvidenceDrawer';
import ComponentCatalog, { trustLabels } from './ComponentCatalog';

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

function answerBlocks(text: string, protectedLines: Set<number>) {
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
        if (protectedLines.has(i) || protectedLines.has(i + 1) ||
            !lines[i].includes('|') || /^(?: {4}| {0,3}\t)/.test(lines[i])) continue;
        const header = tableCells(lines[i]);
        const separators = tableCells(lines[i + 1], false);
        if (!header || !separators || header.length !== separators.length ||
            !separators.every(s => /^:?-{3,}:?$/.test(s))) continue;

        const rows: string[][] = [];
        let end = i + 2;
        while (end < lines.length && !protectedLines.has(end) && !fenceMarker.test(lines[end])) {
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

export function extractCommonMarkDefinitions(text: string) {
    const definitions = new Map<string, string>();
    const protectedLines = new Set<number>();
    function collectDefinitionsPlugin() {
        function collect(node: Nodes) {
            if (node.type === 'definition' && !definitions.has(node.identifier)) {
                // Preserve the source spelling of the identifier. URL and title are already decoded by CommonMark.
                const raw = text.slice(node.position?.start.offset, node.position?.end.offset);
                const label = raw.match(/^\[((?:\\[\s\S]|[^\]\\])*)\]:/)?.[1] ?? node.identifier;
                const url = node.url.replace(/[\r\n]/g, '').replace(/[\\<>]/g, '\\$&').replace(/&/g, '&#38;');
                const title = node.title == null ? '' : ' "' + node.title.replace(/\r\n?|\n/g, ' ')
                    .replace(/[\\"]/g, '\\$&').replace(/&/g, '&#38;') + '"';
                definitions.set(node.identifier, '[' + label + ']: <' + url + '>' + title);
            }
            const pos = node.position;
            if (pos && (node.type === 'code' || node.type === 'definition' ||
                (node.type === 'inlineCode' && pos.start.line !== pos.end.line))) {
                for (let n = pos.start.line - 1; n < pos.end.line; n++) protectedLines.add(n);
            }
            if ('children' in node) node.children.forEach(collect);
        }
        return (tree: Root) => { collect(tree); };
    }
    Markdown({ children: text, skipHtml: true, remarkPlugins: [collectDefinitionsPlugin] });
    return { defsMarkdown: [...definitions.values()].join('\n'), protectedLines };
}

type ShowEvidence = (ref: WorkspaceRef, section?: string) => void;

function remarkWorkspaceCitations(sources: WorkspaceSourceItem[]) {
    return () => (tree: Root, file: { value: unknown }) => {
        const original = String(file.value);
        function split(node: Extract<Nodes, { type: 'text' }>): PhrasingContent[] {
            const start = node.position?.start.offset, end = node.position?.end.offset;
            if (start === undefined || end === undefined) return [node];
            const raw = original.slice(start, end), value = node.value;
            const parts: PhrasingContent[] = [];
            // Keep separate source and decoded cursors. Only a literal opening bracket may start a citation.
            let i = 0, j = 0, last = 0;
            while (i < raw.length && j < value.length) {
                if (raw[i] === '\\' && /[!-/:-@[-\x60{-~]/.test(raw[i + 1] ?? '')) {
                    i += 2; j++;
                    continue;
                }
                if (raw[i] === '&') {
                    const entity = raw.slice(i, i + 36).match(/^&(?:#[xX][\da-fA-F]+|#\d+|[a-zA-Z][\da-zA-Z]+);/);
                    if (entity && !value.startsWith(entity[0], j)) {
                        i += entity[0].length;
                        j += value.codePointAt(j)! > 0xffff ? 2 : 1;
                        continue;
                    }
                }
                if (raw[i] !== value[j]) { i++; continue; }
                if (raw[i] !== '[') { i++; j++; continue; }
                const marker = value.slice(j, j + 1024).match(/^\[([^\[\]\r\n]+)\]/);
                if (!marker || !raw.startsWith(marker[0], i)) { i++; j++; continue; }
                const label = marker[1];
                let index = /^[1-9]\d*$/.test(label) ? Number(label) - 1 : -1;
                let section = '';
                if (index < 0) {
                    const matches = sources.flatMap((s, k) => {
                        const title = s.title.trim();
                        if (!title || !label.trimStart().startsWith(title)) return [];
                        const tail = label.trimStart().slice(title.length).trimStart();
                        return tail.startsWith('·') && tail.slice(1).trim() ? [{ k, title: tail.slice(1).trim() }] : [];
                    });
                    if (matches.length === 1) { index = matches[0].k; section = matches[0].title; }
                }
                if (sources[index] && [...section].length <= 120 && !/[\x00-\x1f\x7f]/.test(section)) {
                    if (last < j) parts.push({ type: 'text', value: value.slice(last, j) });
                    parts.push({ type: 'emphasis', data: { hName: 'button',
                        hProperties: { type: 'button', dataSourceIndex: index, dataSection: section } },
                        children: [{ type: 'text', value: marker[0] }] });
                    last = j + marker[0].length;
                }
                i += marker[0].length;
                j += marker[0].length;
            }
            if (last < value.length) parts.push({ type: 'text', value: value.slice(last) });
            return parts;
        }
        function visit(node: Nodes) {
            if (!('children' in node) || ['link', 'linkReference', 'image', 'imageReference',
                'definition', 'code', 'inlineCode', 'html'].includes(node.type)) return;
            const next: Nodes[] = [];
            for (const child of node.children) {
                if (child.type === 'text') next.push(...split(child));
                else { visit(child); next.push(child); }
            }
            node.children = next as typeof node.children;
        }
        visit(tree);
    };
}

export const Answer = memo(function Answer({ text, pending = false, sources = [], onEvidence }: {
    text: string; pending?: boolean; sources?: WorkspaceSourceItem[]; onEvidence?: ShowEvidence;
}) {
    const { defsMarkdown, protectedLines } = extractCommonMarkDefinitions(text);
    const blocks = answerBlocks(text, protectedLines);
    const prefix = defsMarkdown && blocks.some(b => typeof b !== 'string') ? defsMarkdown + '\n\n' : '';
    const markdown = (value: string, key?: number) => (
        <Markdown key={key} skipHtml disallowedElements={['img']}
            remarkPlugins={!pending && onEvidence ? [remarkWorkspaceCitations(sources)] : []} components={{
            img: () => null,
            button: ({ node, children }) => {
                const doc = sources[Number(node?.properties.dataSourceIndex)];
                const section = String(node?.properties.dataSection || '');
                return doc && !pending && onEvidence ? <button type="button" className={link}
                    title={'查看提取正文 · ' + doc.title}
                    onClick={() => onEvidence(doc, section || undefined)}>{children}</button> : <span>{children}</span>;
            },
            a: ({ href, title, children }) => !pending && href && /^https?:\/\/[^\s\\]+$/i.test(href)
                ? <a href={href} title={title} target="_blank" rel="noopener noreferrer" className="text-accent underline">{children}</a>
                : <span>{children}</span>,
        }}>{prefix + value}</Markdown>
    );

    return (
        <div className="space-y-3 break-words text-sm leading-7 text-ink [&_ol]:list-decimal [&_ol]:pl-5 [&_pre]:overflow-auto [&_ul]:list-disc [&_ul]:pl-5">
            {blocks.map((block, i) => typeof block === 'string' ? markdown(block, i) : (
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
    const clock = useRef(0);
    const issue = useCallback(() => ++clock.current, []);
    const requestSeqRef = useRef(0);
    const activeAbortRef = useRef<AbortController | null>(null);
    const session = useRef<WorkspaceSession | null>(null);
    const obs = useRef(newObservation());
    const [, refreshAudit] = useState(0);
    const [historyRows, setHistoryRows] = useState<WorkspaceSession[]>([]);
    const [storageMessage, setStorageMessage] = useState('');
    const drawerAbortRef = useRef<AbortController | null>(null);
    const sessionInstance = useRef(0);
    const [drawer, setDrawer] = useState<{
        request: WorkspaceEvidenceRequest;
        instance: number;
        observe: (seq: number, data: WorkspaceEvidenceData) => void;
    }>();
    const [exporting, setExporting] = useState(false);
    const closeDrawer = useCallback(() => setDrawer(undefined), []);
    const showEvidence = useCallback<ShowEvidence>((d, section) => {
        const launchThreadId = session.current?.id;
        const launchObs = obs.current;
        if (!launchThreadId) return;
        setDrawer({
            request: { doc_id: d.doc_id, ver: d.doc_version_id ?? undefined, cid: d.compile_id ?? undefined, section },
            instance: sessionInstance.current,
            observe(seq, data) {
                // Reopening the same thread creates a new observation even though its ID is unchanged.
                if (session.current?.id !== launchThreadId || obs.current !== launchObs) return;
                recordGenerationObservation(launchObs, seq, data);
                refreshAudit(v => v + 1);
            },
        });
    }, []);

    const cancelPendingAndActive = useCallback(() => {
        if (pendingTimerRef.current !== null) clearTimeout(pendingTimerRef.current);
        pendingTimerRef.current = null;
        if (activeAbortRef.current) {
            finishAuditObservation(obs.current, requestSeqRef.current);
            activeAbortRef.current.abort();
        }
        requestSeqRef.current = 0;
        activeAbortRef.current = null;
    }, []);

    const switchSession = useCallback((target?: WorkspaceSession) => {
        cancelPendingAndActive();
        drawerAbortRef.current?.abort();
        drawerAbortRef.current = null;
        sessionInstance.current++;
        lastRequest.current = null;
        obs.current = newObservation();
        const selected = target ?? newSession();
        session.current = selected;
        setTurns(selected.turns);
        setFocus(null);
        setCompare([]);
        setMode('auto');
        setTerm('');
        setDocInput('');
        setQuestion('');
        setDraft('');
        setThoughts([]);
        setPending('');
        setDrawer(undefined);
        setExporting(false);
        setError('');
        setStorageMessage('');
    }, [cancelPendingAndActive]);

    const reflectStorage = useCallback((result: StorageResult, id: string) => {
        const current = session.current;
        if (result.status !== 'unavailable') setHistoryRows(result.env.sessions);
        if (!current || current.id !== id) return;
        if (result.status === 'deleted') {
            switchSession();
            setStorageMessage('该会话已在其他标签删除，未重新保存。');
        } else if (result.status === 'saved') {
            const saved = result.env.sessions.find(r => r.id === id);
            if (saved) {
                current.revision = saved.revision;
                current.envelope_rev = saved.envelope_rev;
            }
            setStorageMessage(result.bestEffort ? '浏览器未提供跨标签锁，同步为尽力而为。' : '');
        } else setStorageMessage(result.status === 'too_large' ? '本次内容超限，原有记录已保留。' :
            '未能保存本轮会话，请在离开前导出所需内容。');
    }, [switchSession]);

    const submit = useCallback(async (req: WorkspaceTurnRequest) => {
        cancelPendingAndActive();
        const current = session.current;
        if (!current) return;
        const seq = issue();
        requestSeqRef.current = seq;
        const controller = new AbortController();
        activeAbortRef.current = controller;
        lastRequest.current = req;
        beginAuditObservation(obs.current, seq, req);
        setPending(req.query);
        setError('');
        setThoughts([]);
        setDraft('');
        setQuestion('');
        try {
            const result = await streamWorkspaceTurn(req, controller.signal, frame => {
                if (seq !== requestSeqRef.current) return;
                if (frame.type === 'meta') recordGenerationObservation(obs.current, seq, frame);
                if (frame.type === 'route') observeRoute(obs.current, seq, frame.level);
                if (frame.type === 'thought') setThoughts(old => [...old, { ...frame, timestamp: Date.now() }]);
                else if (frame.type === 'delta') setDraft(old => old + frame.text);
                else refreshAudit(v => v + 1);
            });
            if (seq !== requestSeqRef.current || controller.signal.aborted || session.current !== current) return;
            finishAuditObservation(obs.current, seq, result);
            const turn: Turn = { ...result, question: req.query, context: req.context ?? {}, origin: 'live', issuedSeq: seq };
            current.turns = [...current.turns, turn];
            setTurns(current.turns);
            void saveSession({ ...current }).then(r => reflectStorage(r, current.id));
        } catch (err) {
            if (seq === requestSeqRef.current && !controller.signal.aborted) {
                finishAuditObservation(obs.current, seq);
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
    }, [cancelPendingAndActive, issue, reflectStorage]);

    useEffect(() => {
        switchSession();
        const next = fromUrl(key);
        setFocus(next.focus);
        setTerm(next.term);
        if (next.question) {
            const selected = session.current;
            pendingTimerRef.current = setTimeout(() => {
                if (selected === session.current) void submit({
                    query: next.question, context: bindContext(next.focus, next.term, [], 'auto'),
                });
            }, 0);
        }
        return cancelPendingAndActive;
    }, [key, submit, switchSession, cancelPendingAndActive]);

    useEffect(() => {
        const sync = (e?: StorageEvent) => {
            if (e?.key && e.key !== SESSION_KEY) return;
            const env = loadSessions();
            setHistoryRows(env.sessions);
            if (env.error) {
                setStorageMessage('无法读取本地会话记录。');
                return;
            }
            const current = session.current;
            if (!current || !e) return;
            const fresh = env.sessions.find(s => s.id === current.id);
            if (!fresh && (current.revision > 0 || env.tombstones.includes(current.id) ||
                (env.cleared_at > 0 && current.created_at <= env.cleared_at))) switchSession();
            else if (fresh && fresh.revision > current.revision) {
                setStorageMessage('另一标签更新了此会话。重新打开可查看合并记录。');
            }
        };
        sync();
        window.addEventListener('storage', sync);
        return () => window.removeEventListener('storage', sync);
    }, [switchSession]);

    async function removeHistory(id?: string) {
        const result = await (id ? deleteSession(id) : clearSessions());
        if (result.status !== 'saved') {
            setStorageMessage('删除未完成，请重试。');
            return;
        }
        if (!id || id === session.current?.id) switchSession();
        setHistoryRows(result.env.sessions);
    }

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
    const latest = obs.current.latest_observed_generation ?? turns.at(-1)?.meta;
    const sheet = exporting && turns.length ? reviewSheet(turns, obs.current) : '';
    const typed = { doc_id: docInput.trim(), doc_version_id: null, compile_id: null };
    const shortcuts = focus ? ['文档属性', '版本历史', '总结正文要点'] :
        term ? ['查看本体定义', '查看实体上下游'] : ['查看稽核状态', '比较不同文档的核心要求'];

    return (
        <div className="mx-auto max-w-6xl px-4 py-7 sm:px-6">
            {drawer && <EvidenceDrawer key={JSON.stringify([drawer.instance, drawer.request])} request={drawer.request}
                onClose={closeDrawer} issue={issue} observe={drawer.observe} drawerAbortRef={drawerAbortRef} />}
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
                        <button className={link + ' ml-3'} onClick={() => showEvidence(focus)}>查看提取正文</button>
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
                    <div className="space-y-3 border-t border-line pt-4 text-xs leading-5 text-ink-2">
                        <div className="flex justify-between">
                            <h2 className="font-semibold">本地会话</h2>
                            <button className={link} onClick={() => switchSession()}>新建会话</button>
                        </div>
                        <p>记录保存在本浏览器。提问会发送最近 10 轮问答原文，后端每条最多保留 500 字，合计最多 4000 字。</p>
                        <div className="max-h-48 space-y-2 overflow-auto">
                            {historyRows.map(s => <div key={s.id} className="flex items-center gap-2">
                                <button className="flex-1 truncate text-left hover:underline aria-current:text-accent"
                                    aria-current={s.id === session.current?.id ? 'true' : undefined}
                                    onClick={() => switchSession({ ...s })}>{s.turns.length} 轮 · {s.turns[0].question}</button>
                                <button aria-label={'删除会话 ' + s.turns[0].question} onClick={() => void removeHistory(s.id)}>删除</button>
                            </div>)}
                        </div>
                        {!!historyRows.length && <button className={link} onClick={() => {
                            if (window.confirm('清空本浏览器的所有工作台会话？')) void removeHistory();
                        }}>清空本地会话</button>}
                        {storageMessage && <p role="status">{storageMessage}</p>}
                    </div>
                </aside>
                <section className="min-w-0 space-y-4">
                    {!!turns.length && <section className="space-y-3 rounded-xl border border-line bg-surface p-4">
                        <button className={link} aria-expanded={exporting} onClick={() => setExporting(v => !v)}>
                            {exporting ? '收起评审依据单' : '导出评审依据单'}
                        </button>
                        {exporting && <>
                            <p className="text-xs text-warning-ink">草稿仅供人工复核，包含当前会话的问答与来源。下载前请检查敏感信息。</p>
                            <pre className="max-h-72 overflow-auto whitespace-pre-wrap text-xs">{sheet}</pre>
                            <button className={link} onClick={() => downloadReviewSheet(sheet, session.current!.id)}>下载 Markdown 草稿</button>
                        </>}
                    </section>}
                    {!turns.length && !pending && (
                        <div className="rounded-xl border border-line bg-surface px-6 py-10">
                            <h2 className="text-xl font-semibold">想查证什么？</h2>
                            <p className="mt-2 text-sm leading-6 text-ink-2">直接查询版本、术语和稽核状态，或围绕原文提问。需要跨文档比较时，可指定最多四篇文档。</p>
                            {historyRows.length > 0 && (
                                <div className="mt-4 flex flex-wrap items-center gap-2 text-sm text-ink-2">
                                    <span>此浏览器保存了上次会话。历史结果需重新查证。</span>
                                    <button className={link} onClick={() => switchSession({ ...historyRows[0] })}>
                                        恢复最近会话
                                    </button>
                                </div>
                            )}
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
                                {n.code === 'doc_not_searchable' && n.doc_id && <button className={link + ' ml-2'}
                                    onClick={() => showEvidence({ doc_id: n.doc_id!, doc_version_id: null, compile_id: null })}>
                                    查看提取正文</button>}
                            </p>)}
                            {turn.components.map(item => <ComponentCatalog key={item.component} item={item}
                                auditQualification={auditQualification(turn, obs.current)} onEvidence={showEvidence}
                                onReverifyAudit={() => void submit({ query: '查看稽核状态', history: [], context: { mode_hint: 'direct' } })}
                                onFocus={select} onCompare={add} onTerm={selectTerm} />)}
                            {turn.text && <>
                                {turn.route.level !== 'L0' && <p className="text-xs text-ink-2">{trustLabels.llm_analysis}</p>}
                                <Answer text={turn.text} sources={turn.source.sources} onEvidence={showEvidence} />
                            </>}
                            {turn.source.evidence_status === 'no_candidates' && <p>未找到可用正文，请调整查证范围。</p>}
                            {turn.source.evidence_status === 'empty_response' && <p>本轮未生成回答。</p>}
                            {turn.source.evidence_status === 'insufficient_evidence' && <p className="text-warning-ink">证据不足，以下文档仅供参考。</p>}
                            {turn.source.sources.map((doc, idx) => <div key={doc.doc_id} className="flex flex-wrap items-center gap-3 border-t border-line pt-3 text-xs">
                                <Link href={`/wiki/${encodeURIComponent(doc.doc_id)}`} className="mr-auto break-all text-ink-2 hover:underline">
                                    [{idx + 1}] {doc.title} {doc.doc_version_id} {doc.compile_id}
                                </Link>
                                <button className={link} onClick={() => select(doc)}>聚焦文档</button>
                                <button className={link} onClick={() => showEvidence(doc)}>查看提取正文</button>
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
