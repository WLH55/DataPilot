import { describe, expect, it } from "vitest";
import {
  findMatchingRowIndices,
  parseProvenanceSource,
  segmentTextWithProvenance,
} from "@/lib/provenance";
import type { DataRow, ProvenanceEntry } from "@/lib/types";

describe("provenance", () => {
  it("annotates grounded numbers while skipping fenced code blocks, inline code, and ISO dates", () => {
    const entries: ProvenanceEntry[] = [
      {
        token: "$1,250.50",
        value: 1250.5,
        source: "obj_1.revenue[0]",
        obj_id: "obj_1",
        column: "revenue",
      },
      {
        token: "12.5%",
        value: 12.5,
        source: "obj_1.ctr[0]*100%",
        obj_id: "obj_1",
        column: "ctr",
      },
      {
        token: "15",
        value: 15,
        source: "obj_1.orders[1]",
        obj_id: "obj_1",
        column: "orders",
      },
    ];

    const markdown = [
      "在 2026-03-15 当天，营收达到 $1,250.50，点击率为 12.5%，共 15 单（排除 v15 及 150%）。",
      "内联代码 `SELECT 1250.50, 15` 不应被高亮。",
      "```sql",
      "SELECT 15 AS orders, '$1,250.50' AS revenue;",
      "```",
    ].join("\n");

    const segments = segmentTextWithProvenance(markdown, entries);
    const highlighted = segments.filter((seg) => seg.kind === "provenance");

    expect(highlighted.map((seg) => seg.text)).toEqual(["$1,250.50", "12.5%", "15"]);
    expect(highlighted[0].entry?.column).toBe("revenue");
    expect(highlighted[1].entry?.column).toBe("ctr");
    expect(highlighted[2].entry?.column).toBe("orders");

    // Reconstructing all segment texts must equal the exact original string.
    expect(segments.map((seg) => seg.text).join("")).toBe(markdown);
  });

  it("matches longest token first without shadowing shorter prefixes", () => {
    const entries: ProvenanceEntry[] = [
      { token: "12", value: 12, source: "obj_1.a[0]", obj_id: "obj_1", column: "a" },
      { token: "12.5%", value: 12.5, source: "obj_1.b[0]*100%", obj_id: "obj_1", column: "b" },
    ];
    const segments = segmentTextWithProvenance("转化率 12.5%，共 12 组。", entries);
    const highlighted = segments.filter((seg) => seg.kind === "provenance");
    expect(highlighted.map((seg) => seg.text)).toEqual(["12.5%", "12"]);
  });

  it("matches dataset rows within tolerance including percentage *100 and /100 conversions", () => {
    const rows: DataRow[] = [
      { country: "US", revenue: 1250.51, ctr: 0.125, retention_pct: 42.3 },
      { country: "UK", revenue: 840.0, ctr: 0.089, retention_pct: 38.1 },
      { country: "DE", revenue: "1250.49", ctr: 0.1252, retention_pct: 12.5 },
    ];

    // Direct match within abs_tol=0.02 & numeric string support
    expect(
      findMatchingRowIndices(rows, {
        token: "$1,250.50",
        value: 1250.5,
        source: "obj_1.revenue[0]",
        obj_id: "obj_1",
        column: "revenue",
      }),
    ).toEqual([0, 2]);

    // Percentage *100: cell=0.125 -> 12.5%
    expect(
      findMatchingRowIndices(rows, {
        token: "12.5%",
        value: 12.5,
        source: "obj_1.ctr[0]*100%",
        obj_id: "obj_1",
        column: "ctr",
      }),
    ).toEqual([0, 2]);

    // Percentage /100: cell=12.5 -> entry=0.125
    expect(
      findMatchingRowIndices(rows, {
        token: "0.125",
        value: 0.125,
        source: "obj_1.retention_pct[2]",
        obj_id: "obj_1",
        column: "retention_pct",
      }),
    ).toEqual([2]);
  });

  it("falls back to derived provenance row indices for delta and pct_change sources", () => {
    const rows: DataRow[] = [
      { dt: "2026-03-01", revenue: 1000 },
      { dt: "2026-03-02", revenue: 1100 },
      { dt: "2026-03-03", revenue: 1250 },
    ];

    const parsed = parseProvenanceSource("obj_1.revenue.pct_change[0,2]%");
    expect(parsed).toEqual({
      objId: "obj_1",
      column: "revenue",
      rowIndices: [0, 2],
      derivation: "pct_change",
    });

    expect(
      findMatchingRowIndices(rows, {
        token: "+25%",
        value: 25,
        source: "obj_1.revenue.pct_change[0,2]%",
        obj_id: "obj_1",
        column: "revenue",
      }),
    ).toEqual([0, 2]);
  });
});
