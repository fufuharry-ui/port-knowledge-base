import { createPortal } from 'react-dom';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, fetchWorkspaceEvidence, type WorkspaceEvidenceData, type WorkspaceEvidenceRequest } from '@/lib/api';
import { matchEvidenceSection, validWorkspaceEvidence } from '@/lib/workspace-stream';

interface Props {
    request: WorkspaceEvidenceRequest;
    onClose: () => void;
    issue: () => number;
    observe: (seq: number, data: WorkspaceEvidenceData) => void;
    drawerAbortRef?: React.RefObject<AbortController | null>;
}
interface WindowData {
    page: WorkspaceEvidenceData;
    windowStart: number;
    windowEnd: number;
    text: string;
    highlight?: number;
    target?: string;
}
type Action = { kind: 'open' } | { kind: 'append'; old: WindowData } |
    { kind: 'jump'; old: WindowData; offset: number; title: string };

const contentIdentity = (d: WorkspaceEvidenceData) => JSON.stringify([d.library_mode, d.generation_id,
    d.doc.doc_id, d.doc.doc_version_id, d.doc.compile_id, d.body_sha256, d.total_chars]);
const link = 'text-left text-xs font-medium text-accent hover:underline disabled:opacity-50';

// Find the UTF-16 index for a code-point position without allocating an array for a long window.
function highlightLine(text: string, offset: number, marker: React.Ref<HTMLElement>) {
    let index = 0;
    for (const cp of text) {
        if (offset-- === 0) break;
        index += cp.length;
    }
    const newline = text.indexOf('\n', index);
    const end = newline < 0 ? text.length : newline;
    return <>{text.slice(0, index)}<mark ref={marker}>{text.slice(index, end)}</mark>{text.slice(end)}</>;
}

export default function EvidenceDrawer({ request, onClose, issue, observe, drawerAbortRef }: Props) {
    const [view, setView] = useState<WindowData>();
    const [error, setError] = useState('');
    const [busy, setBusy] = useState(false);
    const [changed, setChanged] = useState(false);
    const localAbort = useRef<AbortController | null>(null);
    const abort = drawerAbortRef ?? localAbort;
    const marker = useRef<HTMLElement>(null);
    const close = useRef<HTMLButtonElement>(null);

    const load = useCallback(async (action: Action) => {
        abort.current?.abort();
        const controller = new AbortController();
        abort.current = controller;
        setBusy(true);
        setError('');
        const read = async (req: WorkspaceEvidenceRequest) => {
            const seq = issue();
            const data = await fetchWorkspaceEvidence(req, controller.signal);
            if (controller.signal.aborted || !validWorkspaceEvidence(data, req)) throw new Error();
            observe(seq, data);
            return data;
        };
        try {
            const jump = action.kind === 'jump', append = action.kind === 'append';
            const req = jump ? { ...request, section: action.title, offset: action.offset } :
                append ? { ...request, section: undefined, offset: action.old.windowEnd } : request;
            let page = await read(req);
            let reset = false;
            if (action.kind !== 'open' && contentIdentity(page) !== contentIdentity(action.old.page)) {
                reset = true;
                setView(undefined);
                setChanged(true);
                const first = page;
                page = await read({ ...request, section: jump ? action.title : undefined, offset: jump ? undefined : 0 });
                if (contentIdentity(page) !== contentIdentity(first)) {
                    setError('知识库连续更新，已停止加载。请重试以核验最新正文。');
                    return;
                }
            }
            if (append && !reset) {
                setView({ ...action.old, page: { ...page, matched_section: action.old.page.matched_section,
                    section_ambiguous: action.old.page.section_ambiguous },
                    text: action.old.text + page.body_slice, windowEnd: page.offset + page.slice_chars });
            } else {
                setView({ page, text: page.body_slice, windowStart: page.offset,
                    windowEnd: page.offset + page.slice_chars,
                    target: jump ? action.title : req.section,
                    highlight: jump && !reset ? action.offset : page.matched_section?.char_start });
            }
        } catch (e) {
            if (!controller.signal.aborted) setError(e instanceof ApiError && e.status === 404 ? '文档已不存在。' :
                e instanceof ApiError && e.code === 'evidence_too_large' ? '提取正文超过核验上限。' : '提取正文加载或校验失败。');
        } finally {
            if (abort.current === controller) abort.current = null;
            if (!controller.signal.aborted) setBusy(false);
        }
    }, [request, issue, observe, abort]);

    useEffect(() => {
        const previous = document.activeElement;
        close.current?.focus();
        const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
        document.addEventListener('keydown', escape);
        setView(undefined);
        setChanged(false);
        void load({ kind: 'open' });
        return () => {
            abort.current?.abort();
            document.removeEventListener('keydown', escape);
            if (previous instanceof HTMLElement) previous.focus();
        };
    }, [load, onClose, abort]);
    useEffect(() => { marker.current?.scrollIntoView?.({ block: 'center' }); }, [view?.highlight, view?.windowStart]);

    const page = view?.page;
    const pos = view?.highlight;
    const inside = view && pos !== undefined && pos >= view.windowStart && pos < view.windowEnd;

    if (typeof document === 'undefined') return null;
    return createPortal(<>
        <div aria-hidden="true" data-testid="evidence-drawer-backdrop" onClick={onClose}
            className="fixed inset-0 z-[240] bg-slate-900/35" />
        <div role="dialog" aria-label="提取正文核验抽屉"
            className="fixed inset-y-0 right-0 z-[250] flex w-full max-w-2xl flex-col overflow-hidden border-l border-line bg-surface text-sm shadow-xl">
            <header className="flex shrink-0 items-center justify-between border-b border-line bg-surface px-6 py-4">
                <h2 className="font-semibold">提取正文核验抽屉</h2>
                <button ref={close} className={link} onClick={onClose}>关闭</button>
            </header>
            <div className="flex-1 overflow-y-auto p-6">
                {busy && <p role="status">正在核验…</p>}
                {error && <p role="alert">{error} <button className={link} onClick={() => void load({ kind: 'open' })}>重试</button></p>}
                {changed && <p className="text-warning-ink">内容已变化，已丢弃旧窗口并重新定位。</p>}
                {view && page && <div className="space-y-4 py-4">
                    <h3 className="break-words text-lg font-semibold">{page.doc.title}</h3>
                    <p>{page.doc.doc_id} · {page.generation_id ?? '兼容模式'} {page.doc.doc_version_id} {page.doc.compile_id}</p>
                    <p>当前版提取正文，仅供核验。{page.original_present === null ? '原件留存情况未知' :
                        page.original_present ? '原件已留存' : '未留存原件'}。版式、图表可能与原件不同。</p>
                    {page.requested_ver_matched === false && <p className="text-warning-ink">请求版次已变化，展示当前版。</p>}
                    {page.requested_cid_matched === false && <p className="text-warning-ink">请求编译号已变化。</p>}
                    {!page.doc.searchable && <p>文档暂不可检索。</p>}
                    {page.summary && <details><summary>摘要 · {page.summary.trust === 'v1_compat' ? '兼容模式' : '编译产物'}</summary>
                        <p>{page.summary.abstract}</p></details>}
                    {!!page.sections.length && <details open>
                        <summary>章节大纲{page.sections_truncated && '（仅前 200 项）'}</summary>
                        <nav className="grid max-h-40 gap-2 overflow-auto py-2">
                            {page.sections.map(s => <button key={s.char_start} className={link} disabled={busy} onClick={() => {
                                if (s.char_start >= view.windowStart && s.char_start < view.windowEnd) {
                                    const { ambiguous } = matchEvidenceSection(page.sections, s.title);
                                    setView({ ...view, highlight: s.char_start, target: s.title,
                                        page: { ...page, section_ambiguous: ambiguous, matched_section: s } });
                                    if (view.highlight === s.char_start) marker.current?.scrollIntoView?.({ block: 'center' });
                                } else void load({ kind: 'jump', old: view, offset: s.char_start, title: s.title });
                            }}>{s.title} · {s.char_start}</button>)}
                        </nav>
                    </details>}
                    {page.section_ambiguous && <p role="status">存在重名或多个匹配章节，请在大纲中核对位置。</p>}
                    {view.target && !page.matched_section && !page.section_ambiguous && <p>未定位到指定章节，请核对正文。</p>}
                    {!page.body_available ? <p>提取正文不可用。</p> : <>
                        <p className="text-xs text-ink-2">码点窗口 [{view.windowStart}, {view.windowEnd}) · 共 {page.total_chars} 字</p>
                        <pre className="whitespace-pre-wrap break-words font-sans leading-7">{inside
                            ? highlightLine(view.text, pos - view.windowStart, marker) : view.text}</pre>
                        {page.has_more && <button className={link} disabled={busy}
                            onClick={() => void load({ kind: 'append', old: view })}>加载更多正文</button>}
                    </>}
                </div>}
            </div>
        </div>
    </>, document.body);
}
