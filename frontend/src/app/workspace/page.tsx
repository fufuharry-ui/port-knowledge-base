import { Suspense } from 'react';
import WorkspaceClient from '@/components/workspace/WorkspaceClient';

export default function WorkspacePage() {
    return (
        <Suspense fallback={<p className="p-8 text-sm text-ink-2">正在打开智能工作台…</p>}>
            <WorkspaceClient />
        </Suspense>
    );
}
