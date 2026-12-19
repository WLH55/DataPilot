import { describe, expect, it, vi } from "vitest";
import {
  buildCsvContent,
  buildReportMarkdown,
  downloadPngFromDataUrl,
} from "@/lib/export";
import type { ChatTurnRecord, DataRow } from "@/lib/types";

describe("export utilities", () => {
  it("builds UTF-8 BOM RFC-4180 CSV and neutralizes spreadsheet formula injection on string cells", () => {
    const columns = ["channel", "note", "delta", "formula_hdr"];
    const rows: DataRow[] = [
      {
        channel: 'Google, "Search"',
        note: "=CMD|' /C calc'!A0",
        delta: -42.5,
        formula_hdr: "+SUM(A1:A2)",
      },
      {
        channel: "Meta\nAds",
        note: "-2+3+cmd|' /C calc'!A0",
        delta: 100,
        formula_hdr: "@SUM(1,2)",
      },
      {
        channel: "Organic",
        note: "  =HYPERLINK(\"http://evil\")",
        delta: null,
        formula_hdr: true,
      },
    ];

    const csv = buildCsvContent(columns, rows);
    expect(csv.startsWith("\uFEFF")).toBe(true);

    const withoutBom = csv.slice(1);
    const lines = withoutBom.split("\r\n");
    expect(lines[0]).toBe("channel,note,delta,formula_hdr");
    // Quotes doubled, formula string prefixed with apostrophe, numeric -42.5 preserved as number,
    // and comma-containing '@SUM(1,2) properly wrapped in RFC-4180 quotes
    expect(lines[1]).toBe('"Google, ""Search""",\'=CMD|\' /C calc\'!A0,-42.5,\'+SUM(A1:A2)');
    expect(withoutBom).toContain('"Meta\nAds",\'-2+3+cmd|\' /C calc\'!A0,100,"\'@SUM(1,2)"');
    expect(withoutBom).toContain('Organic,"\'  =HYPERLINK(""http://evil"")",,true');
  });

  it("neutralizes leading newline, bare tab, and bare carriage-return CSV injection payloads", () => {
    const columns = ["col"];
    const rows: DataRow[] = [
      { col: "\n=CMD|' /C calc'!A0" },
      { col: "\tpayload" },
      { col: "\rpayload" },
      { col: " \n+1+1" },
      { col: "  plain text" },
    ];

    const csv = buildCsvContent(columns, rows).slice(1);
    expect(csv).toContain('"\'\n=CMD|\' /C calc\'!A0"');
    expect(csv).toContain("'\tpayload");
    expect(csv).toContain('"\'\rpayload"');
    expect(csv).toContain('"\' \n+1+1"');
    expect(csv).toContain("\r\n  plain text");
  });

  it("rejects non-PNG data URLs and triggers download for valid PNG data URLs", () => {
    expect(() => downloadPngFromDataUrl("chart", "javascript:alert(1)")).toThrow(
      "Invalid PNG data URL.",
    );
    expect(() =>
      downloadPngFromDataUrl("chart", "data:text/html;base64,PHNjcmlwdD4="),
    ).toThrow("Invalid PNG data URL.");

    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    downloadPngFromDataUrl("趋势图", "data:image/png;base64,iVBORw0KGgo=");
    expect(clickSpy).toHaveBeenCalledTimes(1);
    clickSpy.mockRestore();
  });

  it("formats a complete Markdown report with risk banner, charts, SQL logs, and provenance", () => {
    const turn: ChatTurnRecord = {
      id: "turn_001",
      session_id: "sess_001",
      turn_index: 1,
      trace_id: "trace_001",
      question: "过去 7 天各渠道广告花费与 ROAS 如何？",
      requested_mode: "deep",
      resolved_mode: "deep",
      status: "ok",
      summary_text: "Google 渠道 ROAS 最高。",
      report_markdown: "Google 渠道花费 **$1,200**，ROAS 为 **2.4**。",
      is_report: true,
      report_title: "近 7 天广告投放复盘",
      judge_status: "residual_warning",
      risk_banner: "近 2 天存在 72h 归因延迟，数值可能偏低。",
      sql_events: [
        {
          tool_name: "run_warehouse_sql",
          engine: "doris",
          raw_sql: "SELECT channel, SUM(spend) FROM fact_ads GROUP BY channel",
          executed_sql:
            "SELECT channel, SUM(spend) FROM (SELECT * FROM fact_ads WHERE country = 'US') t GROUP BY channel",
          rls_applied: true,
          obj_id: "obj_ads",
          row_count: 2,
          elapsed_ms: 42,
          upstream_ids: [],
          decision: "allowed",
        },
      ],
      chart_blocks: [
        {
          spec: {
            chart_type: "bar",
            obj_id: "obj_ads",
            title: "各渠道花费",
            encodings: { x: "channel", y: ["spend"] },
            note: "仅 US 区域",
          },
          eligible_chart_types: ["line", "bar", "pie", "table"],
        },
      ],
      provenance: [
        {
          token: "$1,200",
          value: 1200,
          source: "obj_ads.spend[0]",
          obj_id: "obj_ads",
          column: "spend",
        },
      ],
      proposed_preferences: [],
      active_obj_ids: ["obj_ads"],
      created_at: "2026-03-15T10:00:00Z",
    };

    const md = buildReportMarkdown(turn);
    expect(md).toContain("# 近 7 天广告投放复盘");
    expect(md).toContain("深度分析 (Deep)");
    expect(md).toContain("72h 归因延迟");
    expect(md).toContain("## 图表清单");
    expect(md).toContain("柱状图");
    expect(md).toContain("## 执行 SQL 审计记录");
    expect(md).toContain("已注入行级权限 (RLS)");
    expect(md).toContain("WHERE country = 'US'");
    expect(md).toContain("## 关键数字溯源");
    expect(md).toContain("| $1,200 | `obj_ads` | `spend` | `obj_ads.spend[0]` |");
  });
});
