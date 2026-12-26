import { act, fireEvent, render, screen } from '@testing-library/react';
import EntityGraphPage from '@/app/entity-graph/page';
import * as api from '@/lib/api';

function graph(term: string, neighbors: string[] = []): api.EntityGraphData {
    return { term, neighbors, depth: 1, edges: [], total_edges: 0 };
}

afterEach(() => jest.restoreAllMocks());

test.each(['success', 'error'])('click queries the neighbor at the selected depth and ignores late %s', async late => {
    let resolveOlder!: (value: api.EntityGraphData) => void;
    let rejectOlder!: (error: Error) => void;
    const older = new Promise<api.EntityGraphData>((resolve, reject) => {
        resolveOlder = resolve;
        rejectOlder = reject;
    });
    const lookup = jest.spyOn(api, 'fetchEntityGraph')
        .mockResolvedValueOnce(graph('起点', ['邻居']))
        .mockReturnValueOnce(older)
        .mockResolvedValueOnce(graph('终点', ['下一站']));
    render(<EntityGraphPage />);
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: '起点' } });
    fireEvent.change(screen.getByLabelText('跳数'), { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: '探索' }));
    fireEvent.click(await screen.findByRole('button', { name: '邻居' }));

    expect(input).toHaveValue('邻居');
    expect(lookup).toHaveBeenLastCalledWith('邻居', 1);
    expect(screen.queryByRole('heading', { name: /「起点」/ })).toBeNull();

    fireEvent.change(input, { target: { value: '终点' } });
    fireEvent.click(screen.getByRole('button', { name: '探索' }));
    expect(await screen.findByRole('heading', { name: /「终点」的 1 跳邻居/ })).toBeVisible();
    await act(async () => {
        if (late === 'success') resolveOlder(graph('邻居'));
        else rejectOlder(new Error('查询失败'));
    });
    expect(screen.getByRole('button', { name: '下一站' })).toBeVisible();
    expect(screen.queryByRole('alert')).toBeNull();
});
