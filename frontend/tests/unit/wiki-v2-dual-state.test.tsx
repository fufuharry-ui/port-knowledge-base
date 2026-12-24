import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import WikiPage from '@/app/wiki/page';
import WikiCard from '@/components/WikiCard';
import UploadZone from '@/components/UploadZone';
import * as api from '@/lib/api';

const mockPush = jest.fn();
jest.mock('@/components/ui/Toast', () => ({ useToast: () => ({ push: mockPush }) }));
jest.mock('@/lib/api', () => ({
    ...jest.requireActual('@/lib/api'), fetchWikiIndex: jest.fn(), fetchJobStatus: jest.fn(),
    recompileDoc: jest.fn(),
}));

const job: api.DocJobReceipt = {
    job_id: 'secret', doc_id: 'a', kind: 'recompile', state: 'RUNNING',
    base_generation_id: 'G5', generation_id: null, error_code: null,
    target_compile_id: 'C2', target_doc_version_id: 'V1',
};
const doc: api.DocMeta = { id: 'a', status: 'compiled', doc_version_id: 'V1', compile_id: 'C1',
    searchable: true, original_present: true };
const idle: api.WikiIndexData = {
    total_docs: 1, documents: [doc], generation_id: 'G5', library_mode: 'v2_active', write_busy: false,
};
const index = jest.mocked(api.fetchWikiIndex);
const status = jest.mocked(api.fetchJobStatus);
const tick = () => act(async () => { jest.advanceTimersByTime(3000); });

beforeEach(() => { jest.resetAllMocks(); });
afterEach(() => { jest.useRealTimers(); });

test.each([
    ['legacy_rollback', '上次编译任务已回滚，当前版本保持可用，请稍后重试'],
    ['invalid_ontology', '本体结构校验未通过，操作已取消，现有版本保持不变'],
    ['v2_publish_required', '当前知识库尚未启用版本发布模式，暂不支持原件换版'],
    ['legacy_app_write_disabled', '旧版写入入口已停用，请通过正式接口操作'],
])('safe public message %s', (code, message) => {
    expect(api.getCompileErrorMessage(code)).toBe(message);
    expect(message).not.toMatch(/job_?id|\bpid\b|[\\/]|RuntimeError|\b[45]\d\d\b|API_KEY|BASE_URL|MODEL_NAME|_MODEL\b/i);
});

test('active version and failed replacement are independent and timestamps are safe', () => {
    const view = render(<WikiCard doc={doc} />);
    for (const value of ['bad date string', '2026-12-22', null, undefined, 123, {}]) {
        view.rerender(<WikiCard doc={{ ...doc, ingested_at: value as string,
            latest_job: { ...job, state: 'ROLLED_BACK', error_code: 'timeout' } }} />);
        expect(screen.getByText(/已编译·可检索/)).toBeInTheDocument();
        expect(screen.getByText(/未审阅/)).toBeInTheDocument();
        expect(screen.getByText(/超时/)).toBeInTheDocument();
        expect(screen.queryByText(/Invalid Date|secret/)).toBeNull();
    }
    for (const type of ['legacy_raw', 'legacy_error'] as const) {
        view.rerender(<WikiCard doc={{ id: 'a', doc_version_id: 'V1', status: type }} />);
        expect(screen.getByTestId('status-badge')).toHaveTextContent(type === 'legacy_raw' ? '待编译' : '历史异常');
    }
});

test('busy recheck while confirm is open', () => {
    const remove = jest.fn();
    const view = render(<WikiCard doc={doc} onDelete={remove} />);
    fireEvent.click(screen.getByTestId('delete-btn'));
    expect(screen.getByText(/历史.*保留/)).toBeInTheDocument();
    view.rerender(<WikiCard doc={doc} onDelete={remove} writeBusy />);
    expect(screen.getByTestId('delete-btn')).toBeDisabled();
    fireEvent.click(screen.getByText('确认删除'));
    expect(remove).not.toHaveBeenCalled();
});

test.each([undefined, '', 'private_job_id'])('upload processing distinguishes receipt %s', async job_id => {
    const file = new File(['content'], 'doc.txt');
    const { container } = render(<UploadZone onUpload={async () => ({ status: 'processing', job_id })} />);
    await act(async () => { fireEvent.change(container.querySelector('input')!, { target: { files: [file] } }); });
    expect(!!screen.queryByText(/异步发布/)).toBe(Boolean(job_id));
    expect(container.textContent).not.toContain('private_job_id');
});

test.each(['active', 'doc', 'busy'])('keeps polling for %s', async mode => {
    jest.useFakeTimers();
    index.mockResolvedValueOnce({ ...idle, write_busy: mode === 'busy',
        active_job: mode === 'active' ? job : null,
        documents: [{ ...doc, latest_job: mode === 'doc' ? job : null }] }).mockResolvedValue(idle);
    status.mockResolvedValue({ ...job, state: 'ROLLED_BACK', error_code: 'timeout' });
    await act(async () => { render(<WikiPage />); });
    expect(screen.getByTestId('compiling-hint')).toBeInTheDocument();
    await tick();
    expect(index).toHaveBeenCalledTimes(2);
    if (mode !== 'busy') expect(mockPush).toHaveBeenCalledWith(api.getCompileErrorMessage('timeout'), 'error');
    await tick();
    expect(index).toHaveBeenCalledTimes(2);
});

test('local receipt survives transient failure and G5 until G10 is applied', async () => {
    jest.useFakeTimers();
    index.mockResolvedValue(idle);
    status.mockRejectedValueOnce(new Error('network')).mockResolvedValue({
        ...job, state: 'COMMITTED', generation_id: 'G10',
    });
    jest.mocked(api.recompileDoc).mockResolvedValue({ job_id: job.job_id, status: 'recompiling' });
    await act(async () => { render(<WikiPage />); });
    await act(async () => { fireEvent.click(screen.getByTestId('recompile-btn')); });
    expect(screen.getByText(/已编译·可检索/)).toBeInTheDocument();
    await tick();
    await tick();
    expect(mockPush).not.toHaveBeenCalled();
    index.mockResolvedValue({ ...idle, generation_id: 'G10' });
    await tick();
    await tick();
    expect(mockPush).toHaveBeenCalledTimes(1);
    expect(mockPush).toHaveBeenCalledWith(expect.any(String), 'success');
    expect(screen.queryByTestId('compiling-hint')).toBeNull();
});

test('404 stops tracking while a stale catalog cannot resubscribe the same id', async () => {
    jest.useFakeTimers();
    index.mockResolvedValue({ ...idle, active_job: job });
    status.mockRejectedValue(new api.ApiError('missing', 404));
    await act(async () => { render(<WikiPage />); });
    await tick();
    index.mockResolvedValue(idle);
    await tick();
    await tick();
    expect(status).toHaveBeenCalledTimes(1);
    expect(mockPush).not.toHaveBeenCalled();
    expect(screen.queryByTestId('compiling-hint')).toBeNull();
});

test('rollback waits until the actual applied catalog no longer lists that job in progress', async () => {
    jest.useFakeTimers();
    index.mockResolvedValue({ ...idle, documents: [{ ...doc, latest_job: job }] });
    status.mockResolvedValue({ ...job, state: 'ROLLED_BACK', error_code: 'interrupted' });
    await act(async () => { render(<WikiPage />); });
    await tick();
    expect(mockPush).not.toHaveBeenCalled();
    index.mockResolvedValue(idle);
    await tick();
    await tick();
    expect(mockPush).toHaveBeenCalledTimes(1);
    expect(mockPush).toHaveBeenCalledWith(api.getCompileErrorMessage('interrupted'), 'error');
});

test('multipart replacement, cancellable history and job reads use encoded route segments', async () => {
    const original = global.fetch;
    const request = jest.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    global.fetch = request;
    try {
        const real = jest.requireActual<typeof api>('@/lib/api');
        const file = new File(['abc'], 'new.txt');
        const signal = new AbortController().signal;
        await real.uploadDocVersion('a b', file);
        await real.fetchDocVersions('a b', signal);
        await real.fetchJobStatus('j#1', signal);
        const [endpoint, init] = request.mock.calls[0];
        expect(endpoint).toBe(real.API_BASE + '/api/v1/docs/a%20b/versions');
        expect(init.method).toBe('POST');
        expect(init.body.get('file')).toBe(file);
        expect(request.mock.calls[1]).toEqual([endpoint, { signal }]);
        expect(request.mock.calls[2]).toEqual([real.API_BASE + '/api/v1/jobs/j%231', { signal }]);
    } finally {
        global.fetch = original;
    }
});
