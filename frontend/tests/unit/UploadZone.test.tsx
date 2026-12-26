/**
 * tests/unit/UploadZone.test.tsx — UploadZone 组件 TDD 测试
 * 验证拖拽上传区域的渲染、文件类型验证、上传状态
 */
import '@testing-library/jest-dom';
import React from 'react';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import UploadZone from '@/components/UploadZone';
import { ApiError } from '@/lib/api';

describe('UploadZone', () => {
    test('renders dropzone instruction text', () => {
        render(<UploadZone onUpload={jest.fn()} />);
        expect(screen.getByTestId('dropzone')).toBeInTheDocument();
        const matches = screen.getAllByText(/拖拽文件|点击上传|drag/i);
        expect(matches.length).toBeGreaterThan(0);
    });

    test('shows accepted file types hint', () => {
        render(<UploadZone onUpload={jest.fn()} />);
        expect(screen.getByTestId('accepted-types')).toHaveTextContent(/pdf|md|txt|docx/i);
    });

    test('calls onUpload with file when valid file is dropped', async () => {
        const onUpload = jest.fn().mockResolvedValue({ doc_id: 'doc_001', status: 'raw' });
        render(<UploadZone onUpload={onUpload} />);

        const file = new File(['# Hello'], 'test.md', { type: 'text/markdown' });
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.drop(dropzone, {
            dataTransfer: { files: [file] },
        });

        await waitFor(() => {
            expect(onUpload).toHaveBeenCalledWith(file);
        });
    });

    test('shows error for invalid file type', async () => {
        const onUpload = jest.fn();
        render(<UploadZone onUpload={onUpload} />);

        const file = new File(['binary'], 'virus.exe', { type: 'application/octet-stream' });
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.drop(dropzone, {
            dataTransfer: { files: [file] },
        });

        await waitFor(() => {
            expect(screen.getByTestId('upload-error')).toBeInTheDocument();
        });
        expect(onUpload).not.toHaveBeenCalled();
    });

    test('accepts .pdf file', async () => {
        const onUpload = jest.fn().mockResolvedValue({ doc_id: 'doc_002', status: 'raw' });
        render(<UploadZone onUpload={onUpload} />);

        const file = new File(['%PDF'], 'report.pdf', { type: 'application/pdf' });
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.drop(dropzone, { dataTransfer: { files: [file] } });

        await waitFor(() => {
            expect(onUpload).toHaveBeenCalledWith(file);
        });
    });

    test('keeps individual validation errors and accepts the valid file in a mixed batch', async () => {
        const onUpload = jest.fn().mockResolvedValue({ doc_id: 'doc_valid', skipped: false, status: 'processing' });
        render(<UploadZone onUpload={onUpload} />);
        const empty = new File([], '空附件.txt', { type: 'text/plain' });
        const unsupported = new File(['text'], '错误附件.xyz', { type: 'text/plain' });
        const valid = new File(['资料正文'], '有效资料.txt', { type: 'text/plain' });

        fireEvent.drop(screen.getByTestId('dropzone'), { dataTransfer: { files: [empty, unsupported, valid] } });

        const receipt = await screen.findByTestId('upload-item-doc_valid');
        const alerts = screen.getAllByRole('alert').map(el => el.textContent);
        expect(alerts).toEqual(expect.arrayContaining([expect.stringMatching(/空文件|文件为空/), expect.stringMatching(/不支持/)]));
        expect(onUpload.mock.calls.map(([file]) => file.name)).toEqual(['有效资料.txt']);
        expect(receipt).toHaveTextContent(/有效资料/);
    });

    test('distinguishes acceptance from progress and tells the user where to verify or retry', async () => {
        const onUpload = jest.fn().mockResolvedValue({ doc_id: 'doc_new', status: 'processing', skipped: false });
        render(<UploadZone onUpload={onUpload} />);
        fireEvent.drop(screen.getByTestId('dropzone'), {
            dataTransfer: { files: [new File(['正文'], '资料.txt')] },
        });
        const receipt = await screen.findByTestId('upload-item-doc_new');
        expect(receipt).toHaveTextContent(/已受理/);
        expect(receipt).not.toHaveTextContent(/后台编译中/);
        expect(within(receipt).getByRole('link', { name: /目录/ })).toHaveAttribute('href', '/wiki');
        expect(receipt).toHaveTextContent(/重新上传/);
    });

    test('shows upload progress with doc_id after successful upload', async () => {
        const onUpload = jest.fn().mockResolvedValue({ doc_id: 'doc_001', status: 'raw', title: 'test.md' });
        render(<UploadZone onUpload={onUpload} />);

        const file = new File(['# Test'], 'test.md', { type: 'text/markdown' });
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.drop(dropzone, { dataTransfer: { files: [file] } });

        await waitFor(() => {
            const successItem = screen.getByTestId('upload-item-doc_001');
            expect(successItem).toBeInTheDocument();
        });
    });

    test('shows uploading spinner while uploading', async () => {
        // Simulate slow upload
        const onUpload = jest.fn().mockReturnValue(new Promise(() => { }));
        render(<UploadZone onUpload={onUpload} />);

        const file = new File(['# Test'], 'slow.md', { type: 'text/markdown' });
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.drop(dropzone, { dataTransfer: { files: [file] } });

        await waitFor(() => {
            expect(screen.getByTestId('uploading-spinner')).toBeInTheDocument();
        });
    });

    test('shows drag-over visual feedback on dragenter', () => {
        render(<UploadZone onUpload={jest.fn()} />);
        const dropzone = screen.getByTestId('dropzone');

        fireEvent.dragEnter(dropzone);
        expect(dropzone.className).toMatch(/drag-over|dragover|border-blue|active/i);
    });

    test('shows a friendly upload failure without raw technical detail', async () => {
        const onUpload = jest.fn().mockRejectedValue(
            new Error('RuntimeError OPENAI_API_KEY=sk-secret API error 500'),
        );
        render(<UploadZone onUpload={onUpload} />);
        const file = new File(['# Test'], 'failed.md', { type: 'text/markdown' });

        fireEvent.drop(screen.getByTestId('dropzone'), {
            dataTransfer: { files: [file] },
        });

        expect(await screen.findByText('上传失败，请稍后重试')).toBeInTheDocument();
        expect(screen.queryByText(/OPENAI_API_KEY|sk-secret|API error 500/)).toBeNull();
    });

    test('surfaces fixed 503 copy when compile transaction is unavailable', async () => {
        const onUpload = jest.fn().mockRejectedValue(
            new ApiError(
                '编译任务暂时无法创建，请稍后重试或联系管理员',
                503,
                'compile_transaction_unavailable',
            ),
        );
        render(<UploadZone onUpload={onUpload} />);
        const file = new File(['# Test'], 'busy.md', { type: 'text/markdown' });

        fireEvent.drop(screen.getByTestId('dropzone'), {
            dataTransfer: { files: [file] },
        });

        expect(
            await screen.findByText('编译任务暂时无法创建，请稍后重试或联系管理员'),
        ).toBeInTheDocument();
        expect(screen.queryByText(/job_?id|\bpid\b|RuntimeError|503|API_KEY/i)).toBeNull();
    });

    test('surfaces fixed 503 copy when recovery is required', async () => {
        const onUpload = jest.fn().mockRejectedValue(
            new ApiError(
                '知识库正在恢复或需要管理员处理，暂不可用',
                503,
                'recovery_required',
            ),
        );
        render(<UploadZone onUpload={onUpload} />);
        const file = new File(['# Test'], 'gated.md', { type: 'text/markdown' });

        fireEvent.drop(screen.getByTestId('dropzone'), {
            dataTransfer: { files: [file] },
        });

        expect(
            await screen.findByText('知识库正在恢复或需要管理员处理，暂不可用'),
        ).toBeInTheDocument();
        expect(screen.queryByText(/job_?id|\bpid\b|RuntimeError|503|API_KEY/i)).toBeNull();
    });
});
