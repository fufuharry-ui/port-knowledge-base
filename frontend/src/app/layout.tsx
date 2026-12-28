import type { Metadata } from 'next';
import './globals.css';
import NavBar from '@/components/NavBar';
import { ToastProvider } from '@/components/ui/Toast';

export const metadata: Metadata = {
  title: '智能知识库 · KnowledgeBase',
  description: '基于 Karpathy Context Stuffing 哲学的智能知识库系统 — 零向量数据库，三层渐进式检索',
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>
        <ToastProvider>
          <NavBar />
          <main style={{ paddingTop: '56px', position: 'relative', zIndex: 1 }}>
            {children}
          </main>
        </ToastProvider>
      </body>
    </html>
  );
}
