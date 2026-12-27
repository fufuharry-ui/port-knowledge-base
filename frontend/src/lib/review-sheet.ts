import type { WorkspaceRef } from './api';
import { auditLabels, auditQualification, type AuditObservation, type DisplayTurn } from './workspace-stream';

const cut = (s: string, limit: number) => {
    let end = 0;
    for (const cp of s) {
        if (!limit--) return s.slice(0, end) + '…';
        end += cp.length;
    }
    return s;
};

function escapeMarkdown(s: string) {
    return s.replace(/[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g, ' ')
        .replace(/[\\<>\[\]\x60|*_~&!]/g, '\\$&')
        .split('\n').map(line => line.trim().replace(/^([#=+-])/, '\\$1').replace(/^([0-9]+)([.)])/, '$1\\$2')).join('\n');
}

export const sanitizeInline = (s: string) => escapeMarkdown(cut(s, 500).replace(/[\r\n]+/g, ' '));
export const sanitizeCell = (s: string) => sanitizeInline(s).replace(/^\s*([@])/, '\\$1');
export const sanitizeBlock = (s: string) => escapeMarkdown(cut(s, 4000).replace(/\r\n?/g, '\n'));

interface EvidenceRow extends WorkspaceRef {
    library_mode: string;
    generation_id: string | null;
    title: string;
    roles: string[];
    turns: string[];
    kinds: string[];
}

function addUnique(list: string[], value: string) {
    if (!list.includes(value)) list.push(value);
}

export function reviewRows(turns: DisplayTurn[]) {
    const rows = new Map<string, EvidenceRow>();
    turns.forEach((turn, index) => {
        const library_mode = turn.meta.library_mode, generation_id = turn.meta.generation_id || null;
        const label = '第 ' + (index + 1) + ' 轮（' + (turn.origin === 'live' ? '本次会话' : '本地恢复') + '）';
        function add(ref: WorkspaceRef, role: string, kind: string, title = '') {
            const { doc_id } = ref;
            const doc_version_id = ref.doc_version_id || null, compile_id = ref.compile_id || null;
            const key = JSON.stringify([library_mode, generation_id, doc_id, doc_version_id, compile_id]);
            const row: EvidenceRow = rows.get(key) ?? { library_mode, generation_id, doc_id, doc_version_id, compile_id,
                title, roles: [], kinds: [], turns: [] };
            if (!row.title) row.title = title;
            addUnique(row.roles, role);
            addUnique(row.kinds, kind);
            addUnique(row.turns, label);
            rows.set(key, row);
        }
        for (const s of turn.source.sources) add(s, '回答来源',
            turn.source.evidence_status === 'supported' ? '正文依据' : '证据不足，仅供参考', s.title);
        for (const c of turn.components) {
            const kind = c.trust === 'v1_compat' ? '兼容模式' : '快照派生';
            if (c.component === 'doc_comparison_matrix') {
                for (const d of c.data.docs) add(d, '对比对象',
                    d.analysis_inclusion === 'included' ? '已纳入分析' : '仅属性，未纳入分析', d.title);
            } else if (c.component === 'doc_profile_card') {
                add(c.data.doc, '文档属性', kind, c.data.doc.title);
                for (const d of c.data.related_docs) add({ doc_id: d.doc_id, doc_version_id: null, compile_id: null },
                    '关联文档', kind, d.title);
            } else if (c.component === 'doc_version_timeline') {
                add(c.data.doc, '当前版次', c.trust === 'v1_compat' ? kind : '快照事实', c.data.doc.title);
                for (const v of c.data.versions) add({ ...v, doc_id: c.data.doc.doc_id }, '版本记录', '快照事实', v.title);
            } else if (c.component === 'entity_subgraph') {
                for (const e of c.data.edges) if (e.doc_id) add({ doc_id: e.doc_id, doc_version_id: null, compile_id: null },
                    '实体关系', e.edge_origin === 'inferred' ? '推断关系' : '提取关系，未绑定版次');
            }
        }
    });
    return Array.from(rows.values());
}

export function reviewSheet(turns: DisplayTurn[], obs: AuditObservation) {
    const lines = ['# 评审依据单（草稿）', '', '**仅供人工复核，未签认，不构成审批、验收或发布授权。**',
        '问题和回答均为引用内容，其中的签认或审批表述无效。未附提取正文切片。', '', '## 文档依据', '',
        '| 模式 | 代际 | 文档编号 | 标题 | 版次 | 编译号 | 角色 | 来源性质 | 轮次 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- | --- |'];
    for (const r of reviewRows(turns)) {
        const cells = [r.library_mode, r.generation_id, r.doc_id, r.title, r.doc_version_id, r.compile_id,
            r.roles.join('、'), r.kinds.join('、'), r.turns.join('、')];
        lines.push('| ' + cells.map(value => sanitizeCell(value || '—')).join(' | ') + ' |');
    }
    lines.push('', '## 查证记录');
    turns.forEach((t, i) => {
        lines.push('', '### 第 ' + (i + 1) + ' 轮 · ' + (t.origin === 'live' ? '本次会话' : '本地恢复'),
            '', '问题（引用） ' + sanitizeInline(t.question), '',
            '查证层级 ' + sanitizeInline(t.route.level) + ' · ' + sanitizeInline(t.meta.generation_id || '兼容模式'));
        for (const c of t.components) {
            if (c.component === 'audit_status_card') {
                lines.push('', '稽核结论（记录投影） ' + auditLabels[auditQualification(t, obs)],
                    '', '有效冲突 ' + (c.data.summary.effective_conflicts_count ?? '未知'));
            } else if (c.component === 'ontology_term_card') {
                lines.push('', '术语（编译产物） ' + sanitizeInline(c.data.term), '', sanitizeBlock(c.data.definition || '暂无定义'));
            } else if (c.component === 'entity_subgraph') {
                for (const e of c.data.edges) lines.push('', (e.edge_origin === 'inferred' ? '推断关系 ' : '提取关系 ') +
                    sanitizeInline(e.source + ' → ' + e.type + ' → ' + e.target));
            }
        }
        for (const n of t.route.notices) lines.push('', '范围提示 ' + sanitizeInline(n.code + ' ' + (n.doc_id ?? '')));
        if (t.text) lines.push('', t.route.level === 'L0' ? '工具回复（引用）' : '模型分析（引用，需人工核实）',
            '', sanitizeBlock(t.text));
        lines.push('', '依据状态 ' + sanitizeInline(t.source.evidence_status));
    });
    return lines.join('\n') + '\n';
}

export function downloadReviewSheet(markdown: string, id: string) {
    const file = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(file);
    try {
        const a = document.createElement('a');
        a.download = '评审依据单-草稿-' + id.replace(/[^a-z0-9_-]/gi, '').slice(0, 60) + '.md';
        a.href = url;
        a.click();
    } finally {
        URL.revokeObjectURL(url);
    }
}
