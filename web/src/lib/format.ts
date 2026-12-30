/**
 * Canonical English international standard unit formatter matching backend
 * `src/datapilot/data/guardrails/translator.py` byte-for-byte.
 *
 * Strictly zero Chinese unit aliases.
 */

const CURRENCY_SYMBOLS: Record<string, string> = {
  usd: "$",
  cny: "¥",
  rmb: "¥",
  eur: "€",
  gbp: "£",
  jpy: "¥",
};

const HEADER_IMPLICIT_UNITS = new Set([
  "ratio_0_1",
  "percent",
  "pct",
  "%",
  "count",
  "integer",
  "int",
]);

function formatIntegerWithCommas(intVal: number): string {
  const normalized = Object.is(intVal, -0) || intVal === 0 ? 0 : Math.round(intVal);
  const negative = normalized < 0;
  const digits = Math.abs(normalized).toString();
  const grouped = digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return negative ? `-${grouped}` : grouped;
}

function formatFixedWithCommas(val: number, decimals: number): string {
  const negative = val < 0;
  const absVal = Math.abs(val);
  const fixed = absVal.toFixed(decimals);
  const [intPart, fracPart] = fixed.split(".");
  const groupedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const combined = fracPart !== undefined ? `${groupedInt}.${fracPart}` : groupedInt;
  if (negative && Number(fixed) !== 0) {
    return `-${combined}`;
  }
  return combined;
}

function formatNumberTrimmed(val: number, decimals = 2): string {
  if (Number.isInteger(val)) {
    return formatIntegerWithCommas(val);
  }
  let formatted = formatFixedWithCommas(val, decimals);
  if (formatted.includes(".")) {
    formatted = formatted.replace(/0+$/, "").replace(/\.$/, "");
  }
  if (formatted === "-0") {
    return "0";
  }
  return formatted;
}

function formatCurrency(val: number, symbol: string): string {
  const negative = val < 0;
  const absVal = Math.abs(val);
  const fixed = absVal.toFixed(2);
  const [intPart, fracPart] = fixed.split(".");
  const groupedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const numStr = `${groupedInt}.${fracPart}`;
  if (negative && Number(fixed) !== 0) {
    return `-${symbol}${numStr}`;
  }
  return `${symbol}${numStr}`;
}

export function lookupValueLabel(
  value: unknown,
  valueLabels?: Record<string, string> | null,
): string | null {
  if (value === null || value === undefined || !valueLabels) {
    return null;
  }
  const rawStr = String(value).trim();
  if (rawStr === "") {
    return null;
  }
  if (Object.prototype.hasOwnProperty.call(valueLabels, rawStr)) {
    return valueLabels[rawStr];
  }

  let intNorm: string | null = null;
  if (typeof value === "number" && Number.isFinite(value) && Number.isInteger(value)) {
    intNorm = String(Math.trunc(value));
  } else if (typeof value === "string" && /^[+-]?\d+\.0+$/.test(rawStr)) {
    intNorm = String(Math.trunc(Number(rawStr)));
  }

  if (intNorm !== null && Object.prototype.hasOwnProperty.call(valueLabels, intNorm)) {
    return valueLabels[intNorm];
  }

  const rawCf = rawStr.toLowerCase();
  for (const [k, label] of Object.entries(valueLabels)) {
    if (k.toLowerCase() === rawCf) {
      return label;
    }
    if (intNorm !== null && k === intNorm) {
      return label;
    }
  }
  return null;
}

export function formatHeaderLabel(displayName: string, unit?: string | null): string {
  if (!unit) return displayName;
  const unitClean = unit.trim();
  if (!unitClean || HEADER_IMPLICIT_UNITS.has(unitClean.toLowerCase())) {
    return displayName;
  }
  if (displayName.includes(`(${unitClean})`) || displayName.includes(`（${unitClean}）`)) {
    return displayName;
  }
  return `${displayName} (${unitClean})`;
}

export function formatValue(
  value: unknown,
  unit?: string | null,
  valueLabels?: Record<string, string> | null,
): string {
  const mappedLabel = lookupValueLabel(value, valueLabels);
  if (mappedLabel !== null) {
    return mappedLabel;
  }

  if (value === null || value === undefined) {
    return "—";
  }

  if (typeof value === "boolean") {
    return value ? "是" : "否";
  }

  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      return "—";
    }
    const unitCf = (unit ?? "").trim().toLowerCase();
    if (unitCf === "ratio_0_1") {
      return `${formatNumberTrimmed(value * 100, 2)}%`;
    }
    if (unitCf === "%" || unitCf === "percent" || unitCf === "pct") {
      return `${formatNumberTrimmed(value, 2)}%`;
    }
    const currencySymbol = CURRENCY_SYMBOLS[unitCf];
    if (currencySymbol) {
      return formatCurrency(value, currencySymbol);
    }
    if (unitCf === "count" || unitCf === "integer" || unitCf === "int") {
      return formatIntegerWithCommas(value);
    }
    return formatNumberTrimmed(value, 2);
  }

  return String(value);
}

function formatCompactMagnitude(absVal: number): string {
  if (absVal >= 1_000_000_000) {
    return `${formatNumberTrimmed(absVal / 1_000_000_000, 1)}B`;
  }
  if (absVal >= 1_000_000) {
    return `${formatNumberTrimmed(absVal / 1_000_000, 1)}M`;
  }
  if (absVal >= 1_000) {
    return `${formatNumberTrimmed(absVal / 1_000, 1)}K`;
  }
  return formatNumberTrimmed(absVal, 2);
}

export function formatCompactAxisValue(value: unknown, unit?: string | null): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "";
  }
  const unitCf = (unit ?? "").trim().toLowerCase();
  if (unitCf === "ratio_0_1") {
    return `${formatNumberTrimmed(value * 100, 1)}%`;
  }
  if (unitCf === "%" || unitCf === "percent" || unitCf === "pct") {
    return `${formatNumberTrimmed(value, 1)}%`;
  }
  const negative = value < 0;
  const absVal = Math.abs(value);
  const sign = negative && absVal !== 0 ? "-" : "";
  const currencySymbol = CURRENCY_SYMBOLS[unitCf];
  if (currencySymbol) {
    return `${sign}${currencySymbol}${formatCompactMagnitude(absVal)}`;
  }
  if (unitCf === "count" || unitCf === "integer" || unitCf === "int") {
    if (absVal < 1_000) {
      return formatIntegerWithCommas(value);
    }
    return `${sign}${formatCompactMagnitude(absVal)}`;
  }
  return `${sign}${formatCompactMagnitude(absVal)}`;
}
