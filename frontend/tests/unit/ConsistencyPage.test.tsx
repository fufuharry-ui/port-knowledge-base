import React from 'react';
import { render, act, screen, fireEvent } from '@testing-library/react';
import ConsistencyPage from '@/app/consistency/page';
import * as api from '@/lib/api';

const clean = {
    status: 'success', schema_version: 2, run_id: 'R1', run_status: 'completed' as const,
    total: 0, conflicts_count: 0, contradictions: [], candidates_total: 2, judged_count: 2,
    failed_count: 0, pending_count: 0, persisted: true, publish_confirmed: true, input_current: true,
};
const conflict = { doc_a: 'A', doc_b: 'B', conflict_point: '延迟冲突', confidence: NaN };
const old = { ...clean, contradictions: [conflict], total: 1, conflicts_count: 1 };
const button = () => screen.getByRole('button', { name: /触发稽核/ });

afterEach(() => jest.restoreAllMocks());

test.each([
    { run_status: 'not_run' }, { run_status: 'legacy_unverified' }, { run_status: 'failed' },
    { run_status: 'partial' }, { run_status: 'no_candidates' }, { run_status: 'corrupt_report' },
    { conflicts_count: 1 }, { total: 1 }, { contradictions: [conflict] },
    { persisted: false }, { publish_confirmed: false }, { input_current: false },
    { input_current: null }, { candidates_total: 0, judged_count: 0 }, { judged_count: 1 },
    { failed_count: 1 }, { pending_count: 1 }, { disk_state: 'replaced_unverified' },
])('never claim clean on %j', async change => {
    jest.spyOn(api, 'fetchConsistency').mockResolvedValue({ ...clean, ...change } as api.ConsistencyReport);
    const { container } = render(<ConsistencyPage />);
    await act(async () => {});
    expect(screen.queryByText(/知识库内一致/)).toBeNull();
    expect(container.querySelector('.text-success, [data-role="consistency-clean"]')).toBeNull();
});

test('trusted, current and fully judged only', async () => {
    jest.spyOn(api, 'fetchConsistency').mockResolvedValue(clean);
    const { container } = render(<ConsistencyPage />);
    expect(await screen.findByText(/知识库内一致/)).toBeVisible();
    expect(container.querySelector('.text-success')).not.toBeNull();
});

test('loading and initial errors show neither raw messages nor zero', async () => {
    jest.spyOn(api, 'fetchConsistency').mockRejectedValue(new Error('SECRET'));
    render(<ConsistencyPage />);
    expect(screen.queryAllByText('0')).toHaveLength(0);
    expect(await screen.findByRole('alert')).not.toHaveTextContent('SECRET');
    expect(screen.queryAllByText('0')).toHaveLength(0);
});

test.each([{ persisted: false }, { publish_confirmed: false }, { status: 'error', message: 'SECRET' }])(
    'POST rejection preserves prior report %j', async change => {
        jest.spyOn(api, 'fetchConsistency').mockResolvedValue(old);
        jest.spyOn(api, 'triggerConsistencyCheck').mockResolvedValue({ ...clean, ...change });
        render(<ConsistencyPage />);
        expect(await screen.findByText(/延迟冲突/)).toBeVisible();
        fireEvent.click(button());
        expect(await screen.findByRole('alert')).toHaveTextContent(/历史/);
        expect(screen.getByText(/延迟冲突/)).toBeVisible();
        expect(screen.queryByText(/NaN|SECRET|知识库内一致/)).toBeNull();
    });

test('slow GET cannot overwrite POST, double click submits once', async () => {
    let finish!: (r: api.ConsistencyReport) => void;
    const get = jest.spyOn(api, 'fetchConsistency').mockReturnValue(new Promise(r => { finish = r; }));
    const post = jest.spyOn(api, 'triggerConsistencyCheck').mockResolvedValue(old);
    render(<ConsistencyPage />);
    const b = button();
    act(() => { b.click(); b.click(); });
    expect(await screen.findByText(/延迟冲突/)).toBeVisible();
    await act(async () => finish(clean));
    expect(screen.getByText(/延迟冲突/)).toBeVisible();
    expect(post).toHaveBeenCalledTimes(1);
    expect(get.mock.calls[0][0]?.aborted).toBe(true);
});

test('unmount aborts a pending request', () => {
    const get = jest.spyOn(api, 'fetchConsistency').mockReturnValue(new Promise(() => {}));
    const { unmount } = render(<ConsistencyPage />);
    unmount();
    expect(get.mock.calls[0][0]?.aborted).toBe(true);
});

test('null freshness and damaged historical archive are explicit', async () => {
    const value = { ...clean, run_status: 'failed' as const, input_current: null,
        last_complete_report: { available: false as const, reason: 'snapshot_unavailable_or_corrupt', run_id: 'R0' } };
    jest.spyOn(api, 'fetchConsistency').mockResolvedValue(value);
    render(<ConsistencyPage />);
    expect(await screen.findByText(/时效未验证/)).toBeVisible();
    expect(screen.getByText(/历史完整报告不可用/)).toBeVisible();
});


test.each(['authentication', 'model_quota', 'llm_configuration'])('manual recovery for %s', async error => {
    const failed = { ...clean, run_status: 'failed', judged_count: 0, failed_count: 2,
        failed_pairs: ['B', 'C'].map(doc_b => ({
            doc_a: 'A', doc_b, pair_key: doc_b, outcome: 'llm_error', error, retryable: true,
        })) } as api.ConsistencyReport;
    jest.spyOn(api, 'fetchConsistency').mockResolvedValue(failed);
    const post = jest.spyOn(api, 'triggerConsistencyCheck').mockResolvedValue(clean);
    render(<ConsistencyPage />);
    const retry = await screen.findByRole('button', { name: '仅重试失败项' });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    expect(await screen.findByText(/知识库内一致/)).toBeVisible();
    expect(post).toHaveBeenCalledWith({ retry_failed_only: true, base_run_id: 'R1' }, expect.anything());
});

test('first unconfirmed write remains a warning without fictional history', async () => {
    jest.spyOn(api, 'fetchConsistency').mockResolvedValue({
        ...clean, persisted: false, publish_confirmed: false, disk_state: 'replaced_unverified',
        run_status: 'not_run', candidates_checked: 0,
    });
    const { container } = render(<ConsistencyPage />);
    expect(await screen.findByText(/最新写入未确认/)).toBeVisible();
    expect(screen.queryByText(/历史完整报告|知识库内一致/)).toBeNull();
    expect(container.querySelector('.text-success')).toBeNull();
});
