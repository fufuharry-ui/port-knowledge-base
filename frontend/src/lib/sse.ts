/**
 * src/lib/sse.ts — SSE 流式检索客户端
 * 解析 text/event-stream 响应，逐 chunk 回调
 */
import { buildStreamUrl, type SearchSource } from './api';

export type EvidenceStatus = 'supported' | 'insufficient_evidence' | 'empty_response' | 'no_candidates';
const VALID_EVIDENCE_STATUSES = new Set<EvidenceStatus>([
    'supported', 'insufficient_evidence', 'empty_response', 'no_candidates',
]);

export interface StreamMeta {
    completed: boolean;
    protocol: 'legacy' | 'v2';
    errored: boolean;
}

export interface SSECallbacks {
    onDelta: (text: string) => void;
    onThought?: (step: number, message: string) => void;
    onSource?: (sources: SearchSource[], status: EvidenceStatus | 'invalid') => void;
    onDone: (meta: StreamMeta) => void;
    onError: (err: Error) => void;
}

function normalizeSources(items: unknown): SearchSource[] | null {
    if (!Array.isArray(items)) return null;
    const sources = new Map<string, SearchSource>();
    for (const item of items) {
        // 重复项也要验证，任一非法元素都使整帧失效。
        if (typeof item !== 'object' || item === null || Array.isArray(item)
            || typeof item.doc_id !== 'string' || !item.doc_id.trim()
            || (item.title != null && typeof item.title !== 'string')) return null;
        const doc_id = item.doc_id.trim();
        if (!sources.has(doc_id)) sources.set(doc_id, { doc_id, title: item.title?.trim() || undefined });
    }
    return [...sources.values()];
}

/**
 * 开启 SSE 流式检索
 * @returns AbortController — 调用 .abort() 可取消
 */
export function startStreamSearch(query: string, callbacks: SSECallbacks): AbortController {
    const controller = new AbortController();
    const url = buildStreamUrl(query);

    (async () => {
        try {
            const res = await fetch(url, { signal: controller.signal });
            if (!res.ok || !res.body) {
                throw new Error(`Stream error ${res.status}`);
            }

            const reader = res.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            let protocol: StreamMeta['protocol'] = 'legacy';
            let errored = false;

            while (true) {
                const { done, value } = await reader.read();
                if (controller.signal.aborted) return;
                buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
                const lines = buffer.split('\n');
                buffer = done ? '' : lines.pop() ?? '';

                for (const line of lines) {
                    if (!line.startsWith('data:')) continue;
                    const payload = line.slice(5).trim();
                    if (payload === '[DONE]') {
                        callbacks.onDone({ completed: true, protocol, errored });
                        return;
                    }
                    let parsed;
                    try {
                        parsed = JSON.parse(payload);
                    } catch {
                        errored = true;
                        continue;
                    }
                    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                        errored = true;
                        continue;
                    }
                    if (parsed.protocol === 'search_stream_v2') protocol = 'v2';
                    if (parsed.type === 'thought') {
                        callbacks.onThought?.(parsed.step, parsed.message);
                    } else if (parsed.type === 'error') {
                        errored = true;
                    } else if (parsed.type === 'source') {
                        const sources = VALID_EVIDENCE_STATUSES.has(parsed.evidence_status)
                            ? normalizeSources(parsed.sources) : null;
                        if (sources === null) callbacks.onSource?.([], 'invalid');
                        else callbacks.onSource?.(sources, parsed.evidence_status);
                    } else if (typeof parsed.delta === 'string'
                        && !(callbacks.onSource && parsed.section === 'sources')) {
                        callbacks.onDelta(parsed.delta);
                    }
                }
                if (done) {
                    callbacks.onDone({ completed: false, protocol, errored });
                    return;
                }
            }
        } catch (err) {
            if ((err as Error).name === 'AbortError') return;
            callbacks.onError(err instanceof Error ? err : new Error(String(err)));
        }
    })();

    return controller;
}
