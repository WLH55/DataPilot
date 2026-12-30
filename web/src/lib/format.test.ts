import { describe, expect, it } from "vitest";
import {
  formatCompactAxisValue,
  formatHeaderLabel,
  formatValue,
  isPresetUnit,
  lookupValueLabel,
  resolveUnitPreview,
} from "./format";

describe("formatValue (canonical English international units)", () => {
  it("prioritizes value_labels lookup before numeric formatting including integer-normalized floats", () => {
    const labels = { "2": "Search Top", US: "美国" };
    expect(formatValue(2, "count", labels)).toBe("Search Top");
    expect(formatValue(2.0, "USD", labels)).toBe("Search Top");
    expect(formatValue("2.0", "USD", labels)).toBe("Search Top");
    expect(formatValue("us", null, labels)).toBe("美国");
    expect(lookupValueLabel("99", labels)).toBeNull();
  });

  it("handles null, undefined, NaN, Infinity, and booleans", () => {
    expect(formatValue(null, "USD")).toBe("—");
    expect(formatValue(undefined, "USD")).toBe("—");
    expect(formatValue(Number.NaN, "USD")).toBe("—");
    expect(formatValue(Number.POSITIVE_INFINITY, "%")).toBe("—");
    expect(formatValue(Number.NEGATIVE_INFINITY, "count")).toBe("—");
    expect(formatValue(true)).toBe("是");
    expect(formatValue(false)).toBe("否");
  });

  it("formats ISO 4217 currencies with 2 fixed decimals and sign before symbol", () => {
    expect(formatValue(12345.67, "USD")).toBe("$12,345.67");
    expect(formatValue(88.5, "CNY")).toBe("¥88.50");
    expect(formatValue(88.5, "RMB")).toBe("¥88.50");
    expect(formatValue(100, "EUR")).toBe("€100.00");
    expect(formatValue(42.1, "GBP")).toBe("£42.10");
    expect(formatValue(500, "JPY")).toBe("¥500.00");
    expect(formatValue(-12.5, "USD")).toBe("-$12.50");
    expect(formatValue(-0, "USD")).toBe("$0.00");
  });

  it("formats percentages directly without multiplying by 100 and ratio_0_1 with x100", () => {
    expect(formatValue(44.68, "%")).toBe("44.68%");
    expect(formatValue(44.68, "percent")).toBe("44.68%");
    expect(formatValue(44.5, "pct")).toBe("44.5%");
    expect(formatValue(44.0, "%")).toBe("44%");
    expect(formatValue(0.4468, "ratio_0_1")).toBe("44.68%");
    expect(formatValue(0.5, "ratio_0_1")).toBe("50%");
  });

  it("formats integer counts and custom/null units cleanly without Chinese aliases", () => {
    expect(formatValue(8900, "count")).toBe("8,900");
    expect(formatValue(8900.4, "integer")).toBe("8,900");
    expect(formatValue(1234.5, "int")).toBe("1,235");
    expect(formatValue(1234.5, null)).toBe("1,234.5");
    expect(formatValue(1234.567, "multiplier")).toBe("1,234.57");
    // Ensure Chinese unit aliases are NOT special-cased
    expect(formatValue(100, "美元")).toBe("100");
    expect(formatHeaderLabel("总花费", "USD")).toBe("总花费 (USD)");
    expect(formatHeaderLabel("点击率", "%")).toBe("点击率");
    expect(formatHeaderLabel("倍率", "multiplier")).toBe("倍率 (multiplier)");
  });

  it("formats compact axis ticks for currencies, ratios, and large numbers", () => {
    expect(formatCompactAxisValue(12345, "USD")).toBe("$12.3K");
    expect(formatCompactAxisValue(1_200_000, "USD")).toBe("$1.2M");
    expect(formatCompactAxisValue(1_500_000_000, "USD")).toBe("$1.5B");
    expect(formatCompactAxisValue(-2500, "CNY")).toBe("-¥2.5K");
    expect(formatCompactAxisValue(44.68, "%")).toBe("44.7%");
    expect(formatCompactAxisValue(0.4468, "ratio_0_1")).toBe("44.7%");
    expect(formatCompactAxisValue(8900, "count")).toBe("8.9K");
    expect(formatCompactAxisValue(850, "count")).toBe("850");
  });

  it("identifies preset units and renders live Chinese previews", () => {
    expect(isPresetUnit("")).toBe(true);
    expect(isPresetUnit("USD")).toBe(true);
    expect(isPresetUnit("CNY")).toBe(true);
    expect(isPresetUnit("%")).toBe(true);
    expect(isPresetUnit("ratio_0_1")).toBe(true);
    expect(isPresetUnit("count")).toBe(true);
    expect(isPresetUnit("multiplier")).toBe(false);

    expect(resolveUnitPreview("")).toBe("显示预览：1234.56 → 1,234.56（普通数值）");
    expect(resolveUnitPreview("USD")).toContain("12345.67 → $12,345.67");
    expect(resolveUnitPreview("CNY")).toContain("88.5 → ¥88.50");
    expect(resolveUnitPreview("%")).toContain("44.68 → 44.68%");
    expect(resolveUnitPreview("ratio_0_1")).toContain("0.4468 → 44.68%");
    expect(resolveUnitPreview("count")).toContain("8900 → 8,900");
    expect(resolveUnitPreview("multiplier")).toBe(
      '显示预览：1.35 → 1.35（单位 "multiplier" 自动挂到表头/坐标轴括号）',
    );
  });
});
