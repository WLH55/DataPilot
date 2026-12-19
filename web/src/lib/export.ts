import { CHART_TYPE_META } from "./echarts-builder";
import type { ChatTurnRecord, DataRow } from "./types";

const UTF8_BOM = "\uFEFF";
const FORMULA_PREFIX_RE = /^(?:[\t\r\n]|[\t\r\n ]*[=+\-@])/;

function sanitizeFormulaString(text: string): string {
  return FORMULA_PREFIX_RE.test(text) ? `'${text}` : text;
}

function escapeCsvField(raw: string): string {
  const needsQuotes = /[",\r\n]/.test(raw);
  if (!needsQuotes) {
    return raw;
  }
  return `"${raw.replace(/"/g, '""')}"`;
}

function serializeCsvCell(value: unknown): string {
  if (value === null || value === undefined) {
    return "";
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : "";
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  if (typeof value === "string") {
    return escapeCsvField(sanitizeFormulaString(value));
  }
  return escapeCsvField(sanitizeFormulaString(JSON.stringify(value)));
}

/**
 * Builds an Excel-compatible UTF-8 BOM RFC-4180 CSV string with spreadsheet formula
 * injection neutralization for string cells starting with `=`, `+`, `-`, or `@`.
 */
export function buildCsvContent(columns: readonly string[], rows: readonly DataRow[]): string {
  const headerLine = columns
    .map((col) => escapeCsvField(sanitizeFormulaString(col)))
    .join(",");
  const dataLines = rows.map((row) =>
    columns.map((col) => serializeCsvCell(row[col])).join(","),
  );
  return UTF8_BOM + [headerLine, ...dataLines].join("\r\n");
}

function normalizeFilename(filename: string, ext: string): string {
  const cleaned = filename.trim().replace(/[<>:"/\\|?*\x00-\x1f]+/g, "_") || "datapilot-export";
  return cleaned.toLowerCase().endsWith(ext) ? cleaned : `${cleaned}${ext}`;
}

function triggerDownload(url: string, filename: string, revokeAfter: boolean): void {
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  if (revokeAfter) {
    URL.revokeObjectURL(url);
  }
}

export function downloadCsv(
  filename: string,
  columns: readonly string[],
  rows: readonly DataRow[],
): void {
  const csv = buildCsvContent(columns, rows);
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  triggerDownload(url, normalizeFilename(filename, ".csv"), true);
}

export function downloadPngFromDataUrl(filename: string, dataUrl: string): void {
  if (!dataUrl.startsWith("data:image/png;base64,")) {
    throw new Error("Invalid PNG data URL.");
  }
  triggerDownload(dataUrl, normalizeFilename(filename, ".png"), false);
}

function escapeMarkdownCell(value: string): string {
  return value.replace(/\|/g, "\\|").replace(/\r?\n/g, " ");
}

/**
 * Formats a complete persisted or live analysis turn into a standalone Markdown report.
 */
export function buildReportMarkdown(turn: ChatTurnRecord): string {
  const title = (turn.report_title || turn.question || "DataPilot 分析报告").trim();
  const modeLabel = turn.resolved_mode === "deep" ? "深度分析 (Deep)" : "快速问数 (Fast)";
  const lines: string[] = [
    `# ${title}`,
    "",
    `- **原始问题**：${turn.question}`,
    `- **分析模式**：${modeLabel}`,
    `- **生成时间**：${turn.created_at}`,
    `- **Trace ID**：\`${turn.trace_id}\``,
  ];

  if (turn.risk_banner) {
    lines.push("", `> ⚠️ **自动复核提醒**：${turn.risk_banner}`);
  }

  const narrative = (turn.report_markdown || turn.summary_text || "").trim();
  lines.push("", "## 分析结论", "", narrative || "（暂无文字结论）");

  if (turn.chart_blocks.length > 0) {
    lines.push("", "## 图表清单", "");
    for (const block of turn.chart_blocks) {
      const meta = CHART_TYPE_META[block.spec.chart_type];
      const noteParts = [block.spec.note, block.caption].filter(
        (text): text is string => Boolean(text && text.trim()),
      );
      const suffix = noteParts.length > 0 ? ` — ${noteParts.join("；")}` : "";
      lines.push(
        `- **${block.spec.title}**（${meta.label}，数据对象 \`${block.spec.obj_id}\`）${suffix}`,
      );
    }
  }

  if (turn.sql_events.length > 0) {
    lines.push("", "## 执行 SQL 审计记录", "");
    turn.sql_events.forEach((evt, index) => {
      const sqlToShow = (evt.executed_sql || evt.raw_sql).trim();
      const stats: string[] = [`引擎：${evt.engine}`, `状态：${evt.decision}`];
      if (evt.rls_applied) {
        stats.push("已注入行级权限 (RLS)");
      }
      if (evt.row_count !== null && evt.row_count !== undefined) {
        stats.push(`返回行数：${evt.row_count}`);
      }
      lines.push(`### SQL #${index + 1}（${stats.join(" · ")}）`, "", "```sql", sqlToShow, "```", "");
    });
  }

  if (turn.provenance.length > 0) {
    lines.push(
      "",
      "## 关键数字溯源",
      "",
      "| 报告数值 | 来源对象 | 字段 | 推导路径 |",
      "| --- | --- | --- | --- |",
    );
    for (const item of turn.provenance) {
      lines.push(
        `| ${escapeMarkdownCell(item.token)} | \`${escapeMarkdownCell(item.obj_id)}\` | \`${escapeMarkdownCell(item.column)}\` | \`${escapeMarkdownCell(item.source)}\` |`,
      );
    }
  }

  return `${lines.join("\n").trimEnd()}\n`;
}

export function downloadMarkdown(filename: string, content: string): void {
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  triggerDownload(url, normalizeFilename(filename, ".md"), true);
}
