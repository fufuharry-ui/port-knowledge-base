import React from 'react';
import { act, render, screen } from '@testing-library/react';
import WikiPage from '@/app/wiki/page';
import * as api from '@/lib/api';

const mockPush = jest.fn();
jest.mock('@/components/ui/Toast', () => ({ useToast: () => ({ push: mockPush }) }));
jest.mock('@/lib/api', () => ({
    ...jest.requireActual('@/lib/api'), fetchWikiIndex: jest.fn(), fetchJobStatus: jest.fn(),
}));

const job: api.DocJobReceipt = {
    job_id: 'private-job-123', doc_id: 'docA', kind: 'upload', state: 'RUNNING',
    base_generation_id: 'G1', generation_id: null, error_code: null,
    target_doc_version_id: 'V1', target_compile_id: 'C1',
};
const data: api.WikiIndexData = {
    documents: [], total_docs: 0, library_mode: 'v2_active', generation_id: 'G1',
    write_busy: true, active_job: job,
};
const index = jest.mocked(api.fetchWikiIndex);
const status = jest.mocked(api.fetchJobStatus);
const tick = () => act(async () => { jest.advanceTimersByTime(3000); });
const banner = () => screen.queryByTestId('inflight-upload-banner');
const pending = () => screen.getByTestId('pending-count').textContent;

beforeEach(() => {
    jest.useFakeTimers();
    index.mockReset().mockResolvedValue(data);
    status.mockReset().mockResolvedValue(job);
    mockPush.mockReset();
});
afterEach(() => {
    jest.restoreAllMocks();
    jest.useRealTimers();
});

test.each(['RUNNING', 'ROLLBACKING'] as const)('unlisted upload %s remains visible until settled', async state => {
    index.mockResolvedValue({ ...data, active_job: { ...job, state } });
    await act(async () => { render(<WikiPage />); });
    const action = state === 'ROLLBACKING' ? '回滚' : '编译';
    expect(banner()).toHaveAttribute('role', 'status');
    expect(banner()).toHaveTextContent(job.doc_id);
    expect(banner()).toHaveTextContent(action);
    expect(screen.getByTestId('empty-state')).toHaveTextContent(action);
    expect(screen.getByTestId('empty-state')).not.toHaveTextContent('上传第一份');
    expect(pending()).toBe('1');
    expect(document.body.innerHTML).not.toContain(job.job_id);

    const failed: api.DocJobReceipt = { ...job, state: 'ROLLED_BACK', error_code: 'invalid_ontology' };
    index.mockResolvedValue({ ...data, active_job: null, write_busy: false, recent_unpublished_jobs: [failed] });
    status.mockResolvedValue(failed);
    await tick();
    expect(banner()).toBeNull();
    expect(screen.getByTestId('empty-state')).toHaveTextContent('暂无文档');
    expect(pending()).toBe('0');
    const message = '本体结构校验未通过，操作已取消，现有版本保持不变';
    expect(screen.getByRole('status')).toHaveTextContent(message);
    expect(mockPush).toHaveBeenCalledWith(message, 'error');
    expect(document.body.innerHTML).not.toContain(job.job_id);
});

test.each(['ROLLED_BACK', 'COMMITTED'] as const)('terminal active_job %s does not count', async state => {
    const busy = state === 'ROLLED_BACK';
    index.mockResolvedValue({ ...data, write_busy: busy, generation_id: 'G2',
        active_job: { ...job, state, generation_id: busy ? null : 'G2' } });
    await act(async () => { render(<WikiPage />); });
    expect(banner()).toBeNull();
    expect(pending()).toBe('0');
    expect(!!screen.queryByTestId('compiling-hint')).toBe(busy);
    await tick();
    expect(index).toHaveBeenCalledTimes(busy ? 2 : 1);
    expect(status).not.toHaveBeenCalled();
});

test('unlisted replacements do not trigger the upload banner', async () => {
    index.mockResolvedValue({ ...data, active_job: { ...job, kind: 'new_version' } });
    await act(async () => { render(<WikiPage />); });
    expect(banner()).toBeNull();
    expect(pending()).toBe('1');
});

test('deduplicates catalog and job references and keeps one 3s interval until idle', async () => {
    const start = jest.spyOn(window, 'setInterval');
    const stop = jest.spyOn(window, 'clearInterval');
    index.mockImplementation(async () => ({ ...data, active_job: { ...job }, total_docs: 2,
        documents: [{ id: job.doc_id, status: 'compiling', latest_job: { ...job } },
            { id: 'b', status: 'legacy_raw' }] }));
    await act(async () => { render(<WikiPage />); });
    expect(banner()).toBeNull();
    expect(pending()).toBe('2');
    const position = start.mock.calls.findIndex(([, delay]) => delay === 3000);
    expect(position).toBeGreaterThanOrEqual(0);
    const handle = start.mock.results[position].value;
    await tick();
    await tick();
    expect(status).toHaveBeenCalledTimes(2);
    expect(start.mock.calls.filter(([, delay]) => delay === 3000)).toHaveLength(1);
    expect(stop).not.toHaveBeenCalledWith(handle);
    status.mockResolvedValue({ ...job, state: 'COMMITTED', generation_id: 'G2' });
    index.mockResolvedValue({ ...data, active_job: null, write_busy: false, generation_id: 'G2',
        total_docs: 1, documents: [{ id: job.doc_id, status: 'compiled' }] });
    await tick();
    expect(stop).toHaveBeenCalledWith(handle);
    expect(pending()).toBe('0');
    expect(screen.queryByTestId('compiling-hint')).toBeNull();
});
