import React from 'react';
import { act, render, screen, fireEvent } from '@testing-library/react';
import Detail from '@/app/wiki/[id]/page';
import * as api from '@/lib/api';

let mockId = 'a';
jest.mock('next/navigation', () => ({ useParams: () => ({ id: mockId }) }));
jest.mock('@/lib/api', () => ({
    ...jest.requireActual('@/lib/api'), fetchDocDetail: jest.fn(), fetchDocVersions: jest.fn(),
    fetchGraph: jest.fn(), fetchConsistency: jest.fn(), uploadDocVersion: jest.fn(), fetchJobStatus: jest.fn(),
}));

const detail = jest.mocked(api.fetchDocDetail);
const versions = jest.mocked(api.fetchDocVersions);
const graph = jest.mocked(api.fetchGraph);
const audit = jest.mocked(api.fetchConsistency);
const post = jest.mocked(api.uploadDocVersion);
const status = jest.mocked(api.fetchJobStatus);
const accepted: api.UploadVersionResult = {
    doc_id: 'a', job_id: 'J11', filename: 'file.txt', status: 'processing',
    base_generation_id: 'G5', target_doc_version_id: 'V2', target_compile_id: 'C2',
};
function job(state: api.DocJobReceipt['state'], id = 'J11'): api.DocJobReceipt {
    return { doc_id: 'a', job_id: id, kind: 'new_version', base_generation_id: 'G5', state,
        generation_id: state === 'COMMITTED' ? (id === 'J10' ? 'G5' : 'G6') : null,
        target_doc_version_id: 'V2', target_compile_id: 'C2',
        error_code: state === 'ROLLED_BACK' ? 'timeout' : null };
}
const base: api.DocMeta = {
    id: 'a', generation_id: 'G5', doc_version_id: 'V1', compile_id: 'C1',
    title: '当前资料', status: 'compiled', searchable: true, ingested_at: 123 as unknown as string,
};
const history: api.DocVersionsResponse = {
    doc_id: 'a', generation_id: 'G5', current_doc_version_id: 'V1', current_compile_id: 'C1',
    latest_job: null, versions: ['2026-10-15', null, undefined, 123].map((date, i) => ({
        doc_version_id: 'V' + (i + 1), title: '历史资料' + i, source_type: 'txt', char_count: 3,
        ingested_at: date as string | null, file_hash: null, original_present: true,
        approval_status: 'unreviewed', first_generation_id: 'G1', compile_id: 'C1', is_current: i === 0,
    })),
};
function derived(generation_id = 'G5') {
    graph.mockResolvedValue({ generation_id, nodes: [{ id: 'b', title: '关联资料' }],
        edges: [{ source: 'a', target: 'b', type: 'same_topic' }] });
    audit.mockResolvedValue({ generation_id, status: 'success', run_status: 'completed', publish_confirmed: true,
        effective_contradictions: [{ doc_a: 'a', doc_b: 'b', conflict_point: '冲突证据' }] } as api.ConsistencyReport);
}
function align(generation_id = 'G5', latest_job: api.DocJobReceipt | null = null) {
    detail.mockResolvedValue({ ...base, generation_id, latest_job });
    versions.mockResolvedValue({ ...history, generation_id, latest_job });
    derived(generation_id);
}
function deferred<T>() {
    let resolve!: (data: T) => void;
    let reject!: (e: Error) => void;
    const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
    return { promise, resolve, reject };
}
const missing = new api.ApiError('missing', 404);
const input = () => screen.getByLabelText('上传新版本');
const tick = () => act(async () => { jest.advanceTimersByTime(3000); });
const show = () => act(async () => { render(<Detail />); });
function choose() {
    fireEvent.change(input(), { target: { files: [new File(['new'], 'file.txt')] } });
}

beforeEach(() => {
    jest.useFakeTimers();
    jest.resetAllMocks();
    mockId = 'a';
    align();
    post.mockResolvedValue(accepted);
    status.mockResolvedValue(job('RUNNING'));
});
afterEach(() => { jest.useRealTimers(); });

test('mixed dates, searchable version and neutral review display', async () => {
    await show();
    expect(screen.getByText(/未审阅 · 尚未进入审批流程/)).toBeInTheDocument();
    expect(screen.getByText(/2026-10-15/)).toBeInTheDocument();
    expect(screen.getByText('历史资料3')).toBeInTheDocument();
    expect(input()).toBeEnabled();
});

test('history failure is orthogonal to cross-generation isolation, one group retry only', async () => {
    versions.mockRejectedValue(new api.ApiError('private', 503));
    derived('G6');
    await show();
    for (const load of [detail, versions, graph, audit]) expect(load).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/关联资料|冲突证据|历史资料|private/)).toBeNull();
    expect(screen.getByText(/版本历史加载失败，请重试/)).toBeInTheDocument();
    expect(input()).toBeDisabled();
    align();
    await act(async () => { fireEvent.click(screen.getAllByRole('button', { name: /重试/ })[0]); });
    expect(screen.getByText('关联资料')).toBeInTheDocument();
    expect(screen.getByText(/冲突证据/)).toBeInTheDocument();
    expect(input()).toBeEnabled();
});

test('independent 503 clears formerly aligned versions, retains aligned graph', async () => {
    await show();
    versions.mockRejectedValue(new api.ApiError('private', 503));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '刷新详情' })); });
    expect(versions).toHaveBeenCalledTimes(2);
    expect(input()).toBeDisabled();
    expect(screen.queryByText('历史资料0')).toBeNull();
    expect(screen.getByText('关联资料')).toBeInTheDocument();
});

test.each([404, 503])('primary detail status %i', async code => {
    detail.mockRejectedValue(new api.ApiError('private', code));
    await show();
    expect(screen.getByText(code === 404 ? '文档不存在' : /详情加载失败/)).toBeInTheDocument();
    expect(screen.queryByText(/历史资料|关联资料/)).toBeNull();
});

test('versions 404 means v1 only without a detail generation', async () => {
    versions.mockRejectedValue(missing);
    detail.mockResolvedValue({ id: 'a', title: '旧资料' });
    const view = render(<Detail />);
    await tick();
    expect(screen.getByText('旧资料')).toBeInTheDocument();
    expect(screen.queryByLabelText('上传新版本')).toBeNull();
    view.unmount();
    detail.mockResolvedValue(base);
    await show();
    expect(versions).toHaveBeenCalledTimes(3);
    expect(input()).toBeDisabled();
});

test('same-id terminal dominates RUNNING and null compile matches missing', async () => {
    detail.mockResolvedValue({ ...base, compile_id: undefined, latest_job: job('RUNNING') });
    versions.mockResolvedValue({ ...history, current_compile_id: null, latest_job: job('ROLLED_BACK') });
    await show();
    expect(screen.getByText(/超时/)).toBeInTheDocument();
    expect(input()).toBeEnabled();
    expect(status).not.toHaveBeenCalled();
    expect(detail).toHaveBeenCalledTimes(1);
});

test('server-only 404 stops even with stale RUNNING candidates and permits J12', async () => {
    align('G5', job('RUNNING'));
    status.mockRejectedValueOnce(missing).mockResolvedValue(job('RUNNING', 'J12'));
    await show();
    await tick();
    expect(status).toHaveBeenCalledTimes(1);
    expect(status.mock.calls[0][1]?.aborted).toBe(true);
    expect(input()).toBeEnabled();
    post.mockResolvedValue({ ...accepted, job_id: 'J12' });
    await act(async () => { choose(); });
    await tick();
    expect(status.mock.calls.map(c => c[0])).toEqual(['J11', 'J12', 'J12']);
    expect(status.mock.calls[1][1]?.aborted).toBe(false);
});

test('identical server jobs start one poller, wait for G6, and stop', async () => {
    align('G5', job('RUNNING'));
    status.mockRejectedValueOnce(new TypeError('network')).mockResolvedValue(job('COMMITTED'));
    await show();
    expect(status).toHaveBeenCalledTimes(1);
    await tick();
    expect(input()).toBeDisabled();
    align('G6', job('COMMITTED'));
    await tick();
    expect(input()).toBeEnabled();
    await tick();
    expect(status).toHaveBeenCalledTimes(3);
});

test.each(['COMMITTED', 'ROLLED_BACK'] as const)('J10 cannot replace accepted J11, %s', async state => {
    align('G5', job('COMMITTED', 'J10'));
    await show();
    const refresh = deferred<api.DocMeta>();
    detail.mockReturnValueOnce(refresh.promise);
    fireEvent.click(screen.getByRole('button', { name: '刷新详情' }));
    const delayed = deferred<api.UploadVersionResult>();
    post.mockReturnValueOnce(delayed.promise);
    await act(async () => { choose(); choose(); });
    expect(post).toHaveBeenCalledTimes(1);
    await act(async () => { delayed.resolve(accepted); });
    await act(async () => { refresh.resolve({ ...base, title: '过期详情' }); });
    expect(screen.queryByText('过期详情')).toBeNull();
    await act(async () => { choose(); });
    expect(post).toHaveBeenCalledTimes(1);
    expect(input()).toBeDisabled();
    expect(status.mock.calls[0][0]).toBe('J11');
    status.mockResolvedValue(job(state));
    if (state === 'COMMITTED') {
        await tick();
        expect(input()).toBeDisabled();
        align('G6', job('COMMITTED'));
    }
    await tick();
    expect(input()).toBeEnabled();
    if (state === 'ROLLED_BACK') expect(screen.getByText(/超时/)).toBeInTheDocument();
    const count = status.mock.calls.length;
    await tick();
    expect(status).toHaveBeenCalledTimes(count);
});

test.each(['POST', '404', 'COMMITTED', 'ROLLED_BACK'])('late %s cannot touch J12 after A/B/A', async late => {
    const acceptance = deferred<api.UploadVersionResult>();
    const poll = deferred<api.JobStatusResponse>();
    if (late === 'POST') post.mockReturnValueOnce(acceptance.promise);
    else status.mockReturnValueOnce(poll.promise);
    const view = render(<Detail />);
    await tick();
    await act(async () => { choose(); });
    mockId = 'b';
    await act(async () => { view.rerender(<Detail />); });
    mockId = 'a';
    await act(async () => { view.rerender(<Detail />); });
    post.mockResolvedValue({ ...accepted, job_id: 'J12' });
    status.mockResolvedValue(job('RUNNING', 'J12'));
    await act(async () => { choose(); });
    const owner = status.mock.calls.at(-1)![1]!;
    const refresh = deferred<api.DocMeta>();
    detail.mockReturnValueOnce(refresh.promise);
    fireEvent.click(screen.getByRole('button', { name: '刷新详情' }));
    await act(async () => {
        if (late === 'POST') acceptance.resolve(accepted);
        else if (late === '404') poll.reject(missing);
        else poll.resolve(job(late === 'COMMITTED' ? 'COMMITTED' : 'ROLLED_BACK'));
    });
    await act(async () => { refresh.resolve({ ...base, title: '最新详情' }); });
    expect(screen.getByText('最新详情')).toBeInTheDocument();
    await tick();
    expect(owner.aborted).toBe(false);
    expect(status.mock.calls.at(-1)![0]).toBe('J12');
    expect(input()).toBeDisabled();
});

test('independent history timeout keeps aligned details and allows retry', async () => {
    versions.mockRejectedValueOnce(new DOMException('private', 'TimeoutError'));
    await show();
    expect(screen.getByText(/版本历史加载失败/)).toBeInTheDocument();
    expect(screen.getByText('关联资料')).toBeInTheDocument();
    expect(input()).toBeDisabled();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '重试版本历史' })); });
    expect(input()).toBeEnabled();
});

test.each(['generation_id', 'current_doc_version_id', 'current_compile_id', 'doc_id'])(
    'mismatched versions field %s discards history and retries once', async field => {
        versions.mockResolvedValue({ ...history, [field]: 'wrong' });
        await show();
        expect(detail).toHaveBeenCalledTimes(2);
        expect(input()).toBeDisabled();
        expect(screen.queryByText('历史资料0')).toBeNull();
        expect(screen.getByText('关联资料')).toBeInTheDocument();
    });

test('larger sequence wins over the other endpoint and a single terminal stops polling', async () => {
    const id = 'j000000000012_0000000000000000';
    detail.mockResolvedValue({ ...base, latest_job: job('COMMITTED', 'j000000000011_ffffffffffffffff') });
    versions.mockResolvedValue({ ...history, latest_job: job('RUNNING', id) });
    status.mockResolvedValue(job('RUNNING', id));
    await show();
    expect(status).toHaveBeenCalledTimes(1);
    expect(status.mock.calls[0][0]).toBe(id);
    align('G5', job('ROLLED_BACK', id));
    status.mockResolvedValue(job('ROLLED_BACK', id));
    await tick();
    expect(input()).toBeEnabled();
    expect(screen.getByText(/超时/)).toBeInTheDocument();
    await tick();
    expect(status).toHaveBeenCalledTimes(2);
});

test('distinct legacy candidates confirm both and never re-query one already missing', async () => {
    detail.mockResolvedValue({ ...base, latest_job: job('RUNNING', 'stale') });
    versions.mockResolvedValue({ ...history, latest_job: job('RUNNING', 'live') });
    status.mockImplementation(async id => {
        if (id === 'stale') throw missing;
        return job('RUNNING', id);
    });
    await show();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '刷新详情' })); });
    await tick();
    expect(status.mock.calls.filter(([id]) => id === 'stale')).toHaveLength(1);
    expect(status.mock.calls.at(-1)![0]).toBe('live');
    expect(input()).toBeDisabled();
});

test('stale 404 callback in same document cannot restart a stopped job after J12 acceptance', async () => {
    align('G5', job('RUNNING'));
    status.mockRejectedValueOnce(missing);
    await show();
    post.mockResolvedValue({ ...accepted, job_id: 'J12' });
    status.mockResolvedValue(job('RUNNING', 'J12'));
    await act(async () => { choose(); });
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '刷新详情' })); });
    await tick();
    expect(status.mock.calls.map(([id]) => id)).toEqual(['J11', 'J12', 'J12']);
    expect(input()).toBeDisabled();
});
