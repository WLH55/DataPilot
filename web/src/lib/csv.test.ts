import { describe, expect, it } from "vitest";
import { buildCsvContent, escapeCsvCell } from "./csv";
import type { ColumnDisplayMeta } from "./types";

describe("CSV export builder (UTF-8 BOM + RFC-4180)", () => {
  it("escapes commas, quotes, and newlines per RFC-4180", () => {
    expect(escapeCsvCell("plain")).toBe("plain");
    expect(escapeCsvCell("a,b")).toBe('"a,b"');
    expect(escapeCsvCell('say "hi"')).toBe('"say ""hi"""');
    expect(escapeCsvCell("line1\nline2")).toBe('"line1\nline2"');
  });

  it("prepends UTF-8 BOM and uses display headers plus translated/formatted values", () => {
    const columns: ColumnDisplayMeta[] = [
      {
        key: "slot",
        display_name: "广告位",
        source_kind: "column",
        lane: "green",
        unit: null,
        metric_code: null,
        table_ref: null,
        column_name: "slot",
        is_masked: false,
        value_type: "categorical",
        semantic_role: "dimension",
      },
      {
        key: "cost",
        display_name: "总花费 (USD)",
        source_kind: "metric",
        lane: "green",
        unit: "USD",
        metric_code: "cost",
        table_ref: null,
        column_name: null,
        is_masked: false,
        value_type: "numeric",
        semantic_role: "measure",
      },
      {
        key: "ctr",
        display_name: "点击率",
        source_kind: "metric",
        lane: "green",
        unit: "%",
        metric_code: "ctr",
        table_ref: null,
        column_name: null,
        is_masked: false,
        value_type: "numeric",
        semantic_role: "measure",
      },
    ];

    const csv = buildCsvContent(
      columns,
      [
        { slot: 2, cost: 12345.67, ctr: 44.68 },
        { slot: 1, cost: null, ctr: 12.5 },
      ],
      { slot: { "1": 'Feed, "Top"', "2": "Search Top" } },
    );

    expect(csv.startsWith("\uFEFF")).toBe(true);
    const lines = csv.slice(1).split("\r\n");
    expect(lines).toEqual([
      "广告位,总花费 (USD),点击率",
      'Search Top,"$12,345.67",44.68%',
      '"Feed, ""Top""",,12.5%',
    ]);
  });
});
