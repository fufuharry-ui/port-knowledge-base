'use client';

import Link from 'next/link';
import type { WorkspaceRef } from '@/lib/api';
import { auditLabels, type AuditQualification, type Trust, type WorkspaceComponent } from '@/lib/workspace-stream';

export const trustLabels: Record<Trust, string> = {
    snapshot_fact: '快照事实', snapshot_derived: '快照派生', compiled_artifact: '编译产物',
    inferred_relation: '推断关系', audit_store_projection: '稽核记录投影', v1_compat: '兼容模式',
    llm_analysis: '模型分析',
};

const catalog: Record<WorkspaceComponent['component'], string> = {
    doc_profile_card: '文档属性', doc_version_timeline: '版本历史', ontology_term_card: '本体定义',
    entity_subgraph: '实体上下游', audit_status_card: '稽核状态', doc_comparison_matrix: '文档对比',
};

interface Props {
    item: WorkspaceComponent;
    onFocus: (doc: WorkspaceRef) => void;
    onCompare: (doc: WorkspaceRef) => void;
    onTerm: (term: string) => void;
    onEvidence?: (doc: WorkspaceRef) => void;
    auditQualification?: AuditQualification;
    onReverifyAudit?: () => void;
}

const action = 'text-xs font-medium text-accent hover:underline';
const missing = (doc_id: string) => ({ doc_id, doc_version_id: null, compile_id: null });

export default function ComponentCatalog({ item, onFocus, onCompare, onTerm, onEvidence,
    auditQualification = 'restored_history', onReverifyAudit }: Props) {
    const evidence = (doc: WorkspaceRef) => onEvidence &&
        <button className={action} onClick={() => onEvidence(doc)}>查看提取正文</button>;
    function actions(doc: WorkspaceRef) {
        return (
            <div className="flex flex-wrap gap-3">
                <button className={action} onClick={() => onFocus(doc)}>聚焦文档</button>
                <button className={action} onClick={() => onCompare(doc)}>加入对比</button>
                {evidence(doc)}
                <Link className={action} href={`/wiki/${encodeURIComponent(doc.doc_id)}`}>打开详情</Link>
            </div>
        );
    }
    function body() {
        switch (item.component) {
            case 'doc_profile_card': {
                const { doc, related_docs } = item.data;
                return <>
                    <h4 className="font-medium">{doc.title}</h4>
                    <p>{doc.doc_version_id} {doc.compile_id} · {doc.source_type ?? '类型未知'} · {doc.char_count ?? '未知'} 字</p>
                    <p>摄入时间 · {doc.ingested_at ?? '未记录'}</p>
                    {actions(doc)}
                    {related_docs.map(d => (
                        <div key={d.doc_id} className="border-t border-line pt-2">
                            {d.title} · {d.relations.map(r => r.type).join('、')}
                            {actions(missing(d.doc_id))}
                        </div>
                    ))}
                </>;
            }
            case 'doc_version_timeline':
                return <>
                    <h4>{item.data.doc.title}</h4>
                    {!item.data.versions.length && <p>当前知识库未提供版本历史。</p>}
                    {item.data.versions.map(v => (
                        <p key={v.doc_version_id} className="border-l-2 border-accent pl-3">
                            <b>{v.doc_version_id} {v.compile_id}</b> · {v.title} {v.is_current && '（当前）'}
                            <br />首次生效于 {v.first_generation_id} · {v.original_present ? '原件已留存' : '未留存原件'}
                            {' '}{evidence({ doc_id: item.data.doc.doc_id, doc_version_id: v.doc_version_id, compile_id: v.compile_id })}
                        </p>
                    ))}
                    {actions(item.data.doc)}
                </>;
            case 'ontology_term_card':
                return <>
                    <h4 className="font-semibold">{item.data.term}</h4>
                    <p>{item.data.definition || '暂无定义'}</p>
                    {item.data.parent && <button className={action} onClick={() => onTerm(item.data.parent!)}>上位概念 · {item.data.parent}</button>}
                    <div className="flex flex-wrap gap-3">
                        {item.data.children.map(term => <button key={term} className={action} onClick={() => onTerm(term)}>{term}</button>)}
                    </div>
                </>;
            case 'entity_subgraph':
                return <>
                    <p>{item.data.term} · 共 {item.data.total_neighbors} 个邻居，展示 {item.data.edges.length} / {item.data.total_edges} 条关系</p>
                    {item.data.edges.map((edge, i) => (
                        <div key={i} className="flex flex-wrap items-center gap-2 border-t border-line py-2">
                            <button className={action} onClick={() => onTerm(edge.source)}>{edge.source}</button>
                            <span>→ {edge.type} →</span>
                            <button className={action} onClick={() => onTerm(edge.target)}>{edge.target}</button>
                            {edge.edge_origin === 'inferred' ?
                                <span className="rounded bg-warning-soft px-2 text-xs text-warning-ink">推断边</span> :
                                <button className={action} onClick={() => onFocus(missing(edge.doc_id!))}>查证出处</button>}
                            {edge.edge_origin === 'extracted_with_doc' && edge.doc_id && evidence(missing(edge.doc_id))}
                        </div>
                    ))}
                </>;
            case 'audit_status_card': {
                const { summary, effective_contradictions } = item.data;
                const qualified = auditQualification === 'verified_clean' && !summary.clean_verified
                    ? 'unverified' : auditQualification;
                return <>
                    <p className={qualified === 'verified_clean' ? 'text-success-ink' : 'text-warning-ink'}>
                        {auditLabels[qualified]}
                    </p>
                    {onReverifyAudit && <button className={action} onClick={onReverifyAudit}>重新查证稽核状态</button>}
                    <p>已判断 {summary.judged_count ?? '—'} / {summary.candidates_total ?? '—'} · 失败 {summary.failed_count ?? '—'} · 待处理 {summary.pending_count ?? '—'}</p>
                    <p>有效冲突 {summary.effective_conflicts_count ?? '—'} 项</p>
                    {effective_contradictions.map((row, i) => (
                        <p key={i}>{row.doc_a} ↔ {row.doc_b} · {row.conflict_point || '未注明冲突点'}</p>
                    ))}
                    <Link href="/consistency" className={action}>查看稽核记录</Link>
                </>;
            }
            case 'doc_comparison_matrix':
                return <>
                    {item.data.analysis_mode === 'metadata_only_single_evidence' &&
                        <p className="text-warning-ink">仅一篇正文进入分析，其余文档仅展示属性，无法进行完整对比。</p>}
                    <div className="overflow-x-auto">
                        <table className="w-full text-left text-xs leading-6">
                            <thead><tr><th>文档</th><th>版次 / 编译</th><th>正文依据</th></tr></thead>
                            <tbody>{item.data.docs.map(d => (
                                <tr key={d.doc_id} className="border-t border-line">
                                    <td className="py-2 pr-2"><button className={action} onClick={() => onFocus(d)}>{d.title}</button> {evidence(d)}</td>
                                    <td>{d.doc_version_id ?? '—'} / {d.compile_id ?? '—'}</td>
                                    <td className="whitespace-nowrap">{d.analysis_inclusion === 'included' ? '已纳入' : '未纳入'}</td>
                                </tr>
                            ))}</tbody>
                        </table>
                    </div>
                </>;
        }
    }
    return (
        <section className="my-3 space-y-3 rounded-xl border border-line bg-page p-4 text-sm leading-6 text-ink-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="font-semibold text-ink">{catalog[item.component]}</h3>
                <span className="text-xs text-ink-2">{trustLabels[item.trust]}</span>
            </div>
            {body()}
        </section>
    );
}
