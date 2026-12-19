"use client";

import { Children, isValidElement, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { segmentTextWithProvenance } from "@/lib/provenance";
import type { ProvenanceEntry } from "@/lib/types";

interface MarkdownRendererProps {
  content: string;
  provenance?: readonly ProvenanceEntry[];
  onProvenanceClick?: (entry: ProvenanceEntry) => void;
  compact?: boolean;
}

function annotateChildren(
  children: ReactNode,
  provenance: readonly ProvenanceEntry[],
  onProvenanceClick?: (entry: ProvenanceEntry) => void,
): ReactNode {
  if (provenance.length === 0) {
    return children;
  }

  return Children.map(children, (child, idx) => {
    if (typeof child === "string") {
      const segments = segmentTextWithProvenance(child, provenance);
      if (segments.length === 1 && segments[0].kind === "text") {
        return child;
      }
      return segments.map((seg, segIdx) => {
        if (seg.kind === "provenance" && seg.entry) {
          const entry = seg.entry;
          return (
            <button
              key={`prov-${idx}-${segIdx}-${entry.obj_id}-${entry.token}`}
              type="button"
              onClick={() => onProvenanceClick?.(entry)}
              title={`已核验来源：${entry.obj_id}.${entry.column || entry.source}（点击定位明细行）`}
              className="dp-provenance-chip"
            >
              {seg.text}
            </button>
          );
        }
        return <span key={`txt-${idx}-${segIdx}`}>{seg.text}</span>;
      });
    }
    if (isValidElement(child)) {
      return child;
    }
    return child;
  });
}

export function MarkdownRenderer({
  content,
  provenance = [],
  onProvenanceClick,
  compact = false,
}: MarkdownRendererProps) {
  const wrap = (children: ReactNode) =>
    annotateChildren(children, provenance, onProvenanceClick);

  const components: Components = {
    h1: ({ children }) => (
      <h1
        className={`${compact ? "mt-3 mb-1.5 text-base" : "mt-5 mb-2.5 text-lg"} font-semibold tracking-tight text-[var(--text-primary)] first:mt-0`}
      >
        {wrap(children)}
      </h1>
    ),
    h2: ({ children }) => (
      <h2
        className={`${compact ? "mt-3 mb-1.5 text-sm" : "mt-5 mb-2 text-base"} font-semibold tracking-tight text-[var(--text-primary)] first:mt-0`}
      >
        {wrap(children)}
      </h2>
    ),
    h3: ({ children }) => (
      <h3
        className={`${compact ? "mt-2.5 mb-1 text-sm" : "mt-4 mb-1.5 text-sm"} font-semibold text-[var(--text-primary)] first:mt-0`}
      >
        {wrap(children)}
      </h3>
    ),
    p: ({ children }) => (
      <p className={`${compact ? "my-1.5 text-sm" : "my-2.5 text-sm"} leading-6 text-[var(--text-primary)] first:mt-0 last:mb-0`}>
        {wrap(children)}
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
    li: ({ children }) => <li className="pl-0.5">{wrap(children)}</li>,
    strong: ({ children }) => (
      <strong className="font-semibold text-[var(--text-primary)]">{wrap(children)}</strong>
    ),
    em: ({ children }) => <em className="italic">{wrap(children)}</em>,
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
        {wrap(children)}
      </th>
    ),
    td: ({ children }) => (
      <td className="tabular-nums whitespace-nowrap px-3 py-2 text-[var(--text-primary)]">
        {wrap(children)}
      </td>
    ),
    hr: () => <hr className="my-4 border-[var(--border-hairline)]" />,
    a: ({ href, children }) => {
      const safeHref =
        href && /^(https?:\/\/|mailto:|\/(?!\/))/i.test(href.trim()) ? href.trim() : undefined;
      if (!safeHref) {
        return <span>{children}</span>;
      }
      return (
        <a
          href={safeHref}
          target={safeHref.startsWith("/") ? undefined : "_blank"}
          rel={safeHref.startsWith("/") ? undefined : "noopener noreferrer"}
          className="font-medium text-[var(--accent-primary)] underline decoration-teal-600/40 underline-offset-2 hover:text-[var(--accent-hover)]"
        >
          {children}
        </a>
      );
    },
  };

  return (
    <div className="min-w-0 break-words">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {content}
      </ReactMarkdown>
    </div>
  );
}
