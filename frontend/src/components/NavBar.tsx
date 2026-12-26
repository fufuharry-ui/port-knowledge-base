'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import {
    Anchor, BookOpen, Search, Network, ListTree, Share2, ShieldCheck, MessageSquareText, Upload, PanelsTopLeft,
} from 'lucide-react';
import { cn } from '@/lib/utils';

export const flows = [
    { name: '知识建设', links: [
        ['/wiki', '知识库', BookOpen], ['/upload', '上传', Upload], ['/consistency', '稽核', ShieldCheck],
    ] },
    { name: '智能查证', links: [
        ['/workspace', '工作台', PanelsTopLeft], ['/search', '检索', Search], ['/qa', '问答', MessageSquareText],
    ] },
    { name: '关联探索', links: [
        ['/graph', '知识图谱', Network], ['/ontology', '本体', ListTree], ['/entity-graph', '实体', Share2],
    ] },
] as const;

export default function NavBar() {
    const pathname = usePathname();
    return (
        <header className="nav-glass fixed inset-x-0 top-0 z-[200] h-14">
            <nav className="mx-auto flex h-full max-w-6xl items-center justify-between gap-2 px-3 lg:px-6">
                <Link href="/" aria-label="智能知识库首页" aria-current={pathname === '/' ? 'page' : undefined}
                    className="flex shrink-0 items-center gap-2 text-sm font-bold text-ink">
                    <span className="grid h-7 w-7 place-items-center rounded-md bg-accent text-white">
                        <Anchor size={16} />
                    </span>
                    <span className="hidden sm:inline">智能知识库</span>
                </Link>
                <div className="flex min-w-0 items-center gap-2 overflow-x-auto md:overflow-visible">
                    {flows.map(({ name, links }) => (
                        <div key={name} role="group" aria-label={name}
                            className="flex shrink-0 items-center rounded-full border border-line bg-subtle p-0.5">
                            {links.map(([href, label, Icon]) => {
                                const active = pathname === href || pathname.startsWith(href + '/');
                                return (
                                    <Link key={href} href={href} title={label} aria-label={label}
                                        aria-current={active ? 'page' : undefined}
                                        className={cn('flex items-center gap-1 rounded-full px-2 py-1.5 text-xs font-medium lg:px-2.5 lg:text-[13px]',
                                            active ? 'bg-surface text-accent-ink shadow-xs' : 'text-ink-2 hover:bg-surface hover:text-ink')}>
                                        <Icon size={15} className="md:hidden lg:block" />
                                        <span className="hidden md:inline">{label}</span>
                                    </Link>
                                );
                            })}
                        </div>
                    ))}
                </div>
            </nav>
        </header>
    );
}
