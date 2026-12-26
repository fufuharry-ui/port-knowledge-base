'use client';
import React, { useState, useCallback, useEffect, useRef } from 'react';
import SearchBox from '@/components/SearchBox';
import SearchResult from '@/components/SearchResult';
import { Spinner } from '@/components/ui/Spinner';
import { startStreamSearch, type EvidenceStatus } from '@/lib/sse';
import type { SearchSource } from '@/lib/api';

type PendingSource = { sources: SearchSource[]; status: EvidenceStatus };
const LEGACY_PREFIX = '📎 **来源：** ';
const LEGACY_FOOTER = /\n\n---\n(?:📎 \*\*引用来源:\*\*|🔎 \*\*检索候选（未支持上述问题，仅供参考）:\*\*)(?:\n- (?:\[[^\n\]]+\]|`[^\n`]+`) 《[^\n]+》)+\s*$/;

function parseLegacyAnswer(first: string | null, full: string) {
    if (!first?.startsWith(LEGACY_PREFIX) || !first.endsWith('\n\n')) return null;
    const seen = new Map<string, SearchSource>();
    for (const entry of first.slice(LEGACY_PREFIX.length, -2).split(' | ')) {
        const match = /^`([A-Za-z0-9_][\w.-]*)` ([^`|\r\n]+)$/.exec(entry);
        if (!match || !match[2].trim() || match[0] !== entry) return null;
        const doc_id = match[1];
        if (!seen.has(doc_id)) seen.set(doc_id, { doc_id, title: match[2].trim() });
    }
    let answer = full.slice(first.length);
    let candidates = false;
    for (let i = 0; i < 2; i++) {
        const footer = LEGACY_FOOTER.exec(answer);
        if (!footer) break;
        if (footer[0].startsWith('\n\n---\n🔎')) candidates = true;
        answer = answer.slice(0, footer.index);
    }
    return { answer, sources: answer.trim() ? [...seen.values()] : [], candidates };
}

export default function SearchPage() {
    const [answer, setAnswer] = useState('');
    const [sources, setSources] = useState<SearchSource[]>([]);
    const [sourcesKind, setSourcesKind] = useState<'citations' | 'candidates'>('citations');
    const [isLoading, setIsLoading] = useState(false);
    const [thought, setThought] = useState('');
    const abortRef = useRef<AbortController | null>(null);
    const fullAnswerRef = useRef('');
    const pendingSourceRef = useRef<PendingSource | null>(null);
    const sourceInvalidatedRef = useRef(false);

    useEffect(() => () => abortRef.current?.abort(), []);

    const handleSubmit = useCallback((query: string) => {
        abortRef.current?.abort();
        setAnswer('');
        setSources([]);
        setThought('');
        setIsLoading(true);
        fullAnswerRef.current = '';
        pendingSourceRef.current = null;
        sourceInvalidatedRef.current = false;
        let firstDelta: string | null = null;

        const controller = startStreamSearch(query, {
            onThought: (_step, message) => {
                setThought(message);
            },
            onDelta: (delta) => {
                firstDelta ??= delta;
                fullAnswerRef.current += delta;
                setAnswer(fullAnswerRef.current);
                setThought(''); // 首字到达后清空进度提示
            },
            onSource: (items, status) => {
                if (sourceInvalidatedRef.current) return;
                if (status === 'invalid' || pendingSourceRef.current !== null) {
                    sourceInvalidatedRef.current = true;
                    pendingSourceRef.current = null;
                    return;
                }
                pendingSourceRef.current = { sources: items, status };
            },
            onDone: (meta) => {
                setIsLoading(false);
                setThought('');
                const pending = pendingSourceRef.current;
                pendingSourceRef.current = null;
                if (meta?.completed !== true || meta.errored || sourceInvalidatedRef.current) return;
                if (pending) {
                    if (pending.status === 'supported' || pending.status === 'insufficient_evidence') {
                        setSourcesKind(pending.status === 'supported' ? 'citations' : 'candidates');
                        setSources(pending.sources);
                    }
                    return;
                }
                if (meta.protocol !== 'legacy') return;
                const legacy = parseLegacyAnswer(firstDelta, fullAnswerRef.current);
                if (legacy) {
                    setAnswer(legacy.answer);
                    setSourcesKind(legacy.candidates ? 'candidates' : 'citations');
                    setSources(legacy.sources);
                }
            },
            onError: (err) => {
                sourceInvalidatedRef.current = true;
                pendingSourceRef.current = null;
                setSources([]);
                setAnswer(`⚠️ 检索错误: ${err.message}`);
                setIsLoading(false);
                setThought('');
            },
        });
        abortRef.current = controller;
    }, []);

    return (
        <div className="mx-auto flex max-w-3xl flex-col gap-9 px-6 py-14">
            {/* Hero(居中层级:kicker / title / sub) */}
            <div className="flex flex-col items-center gap-2.5 text-center">
                <span className="font-mono text-[11px] font-medium uppercase tracking-[0.2em] text-accent">
                    Knowledge Search
                </span>
                <h1 className="text-[32px] font-bold tracking-tight text-ink">智能知识检索</h1>
                <p className="text-[13px] text-ink-2">
                    三层渐进式检索 · BM25 初筛 → LLM 精选 → 原文注入
                </p>
            </div>

            <SearchBox onSubmit={handleSubmit} isLoading={isLoading} />

            {/* 进度反馈:检索各阶段提示(消除 14-21s 干等焦虑) */}
            {isLoading && thought && (
                <div className="fade-in flex items-center gap-2.5 rounded-lg border border-accent/20 bg-accent-soft px-4 py-3 text-[13px] text-accent-ink">
                    <Spinner size={14} />
                    {thought}
                </div>
            )}

            <SearchResult answer={answer} sources={sources} sourcesKind={sourcesKind} isLoading={isLoading} />
        </div>
    );
}
