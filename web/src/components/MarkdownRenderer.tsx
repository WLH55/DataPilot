"use client";

import ReactMarkdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";

interface MarkdownRendererProps {
  content: string;
  compact?: boolean;
}

export function MarkdownRenderer({ content, compact = false }: MarkdownRendererProps) {
  const components: Components = {
    h1: ({ children }) => (
      <h1
        className={`${compact ? "mt-3 mb-1.5 text-base" : "mt-5 mb-2.5 text-lg"} font-semibold tracking-tight text-[var(--text-primary)] first:mt-0`}
      >
        {children}
      </h1>
    ),
    h2: ({ children }) => (
      <h2
        className={`${compact ? "mt-3 mb-1.5 text-sm" : "mt-5 mb-2 text-base"} font-semibold tracking-tight text-[var(--text-primary)] first:mt-0`}
      >
        {children}
      </h2>
    ),
    h3: ({ children }) => (
      <h3
        className={`${compact ? "mt-2.5 mb-1 text-sm" : "mt-4 mb-1.5 text-sm"} font-semibold text-[var(--text-primary)] first:mt-0`}
      >
        {children}
      </h3>
    ),
    p: ({ children }) => (
      <p
        className={`${compact ? "my-1.5 text-sm" : "my-2.5 text-sm"} leading-6 text-[var(--text-primary)] first:mt-0 last:mb-0`}
      >
        {children}
      </p>
    ),
    ul: ({ children }) => (
      <ul className="my-2 list-disc space-y-1 pl-5 text-sm leading-6 text-[var(--text-primary)]">
        {children}
      </ul>
    ),
    ol: ({ children }) => (
      <ol className="my-2 list-decimal space-y-1 pl-5 text-sm leading-6 text-[var(--text-primary)]">
        {children}
      </ol>
    ),
    li: ({ children }) => <li className="pl-0.5">{children}</li>,
    strong: ({ children }) => (
      <strong className="font-semibold text-[var(--text-primary)]">{children}</strong>
    ),
    em: ({ children }) => <em className="italic">{children}</em>,
    blockquote: ({ children }) => (
      <blockquote className="my-2.5 rounded-r-lg border-l-3 border-[var(--accent-primary)] bg-[var(--bg-canvas)] px-3.5 py-2 text-sm text-[var(--text-secondary)]">
        {children}
      </blockquote>
    ),
    code: ({ className, children }) => {
      const isBlock = Boolean(className && className.includes("language-"));
      if (isBlock) {
        return (
          <code className="block overflow-x-auto font-mono text-xs leading-5 text-[var(--text-primary)]">
            {children}
          </code>
        );
      }
      return (
        <code className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--text-primary)]">
          {children}
        </code>
      );
    },
    pre: ({ children }) => (
      <pre className="my-2.5 overflow-x-auto rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3 font-mono text-xs">
        {children}
      </pre>
    ),
    table: ({ children }) => (
      <div className="my-3 overflow-x-auto rounded-xl border border-[var(--border-hairline)]">
        <table className="min-w-full border-collapse text-left text-xs">{children}</table>
      </div>
    ),
    thead: ({ children }) => (
      <thead className="bg-[var(--bg-canvas)] text-[var(--text-secondary)]">{children}</thead>
    ),
    tbody: ({ children }) => (
      <tbody className="divide-y divide-[var(--border-hairline)] bg-[var(--bg-surface)]">
        {children}
      </tbody>
    ),
    tr: ({ children }) => <tr className="hover:bg-[var(--bg-canvas)]/60">{children}</tr>,
    th: ({ children }) => (
      <th className="whitespace-nowrap border-b border-[var(--border-hairline)] px-3 py-2 font-semibold">
        {children}
      </th>
    ),
    td: ({ children }) => (
      <td className="tabular-nums whitespace-nowrap px-3 py-2 text-[var(--text-primary)]">
        {children}
      </td>
    ),
    hr: () => <hr className="my-4 border-[var(--border-hairline)]" />,
    a: ({ href, children }) => {
      const safeHref =
        href && /^(https?:\/\/|mailto:|\/(?!\/))/i.test(href.trim()) ? href.trim() : undefined;
      if (!safeHref) {
        return <span className="underline decoration-dotted">{children}</span>;
      }
      return (
        <a
          href={safeHref}
          target="_blank"
          rel="noopener noreferrer"
          className="text-[var(--accent-primary)] underline decoration-teal-600/40 underline-offset-2 hover:text-[var(--accent-hover)]"
        >
          {children}
        </a>
      );
    },
  };

  return (
    <div className="max-w-none break-words">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {content}
      </ReactMarkdown>
    </div>
  );
}
