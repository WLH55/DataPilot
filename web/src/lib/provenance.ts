import type { DataRow, ProvenanceEntry } from "./types";

export interface ProvenanceTextSegment {
  kind: "text" | "provenance";
  text: string;
  entry?: ProvenanceEntry;
}

export interface ParsedProvenanceSource {
  objId: string;
  column: string;
  rowIndices: number[];
  derivation: string | null;
}

export interface RowMatchOptions {
  absTol?: number;
  relTol?: number;
}

const DEFAULT_ABS_TOL = 0.02;
const DEFAULT_REL_TOL = 0.005;

// Protected spans that should never receive clickable number provenance annotations:
// fenced code blocks, inline code, and ISO date/time strings.
const PROTECTED_SPAN_RE =
  /```[\s\S]*?```|`[^`\n]+`|\b\d{4}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?\b/g;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function isWordBoundaryChar(ch: string | undefined): boolean {
  return ch !== undefined && /[A-Za-z0-9_.]/.test(ch);
}

function isRightScaleChar(ch: string | undefined): boolean {
  return ch !== undefined && /[%万亿]/.test(ch);
}

function appendSegment(
  segments: ProvenanceTextSegment[],
  segment: ProvenanceTextSegment,
): void {
  const prev = segments[segments.length - 1];
  if (segment.kind === "text" && prev?.kind === "text") {
    prev.text += segment.text;
    return;
  }
  segments.push(segment);
}

function annotatePlainText(
  text: string,
  entriesByToken: Map<string, ProvenanceEntry>,
  tokenRegex: RegExp,
  out: ProvenanceTextSegment[],
): void {
  tokenRegex.lastIndex = 0;
  let cursor = 0;
  let match: RegExpExecArray | null;

  while ((match = tokenRegex.exec(text)) !== null) {
    const matchedText = match[0];
    const start = match.index;
    const end = start + matchedText.length;

    const prevChar = start > 0 ? text[start - 1] : undefined;
    const nextChar = end < text.length ? text[end] : undefined;
    const tokenEndsWithScale = /[%万亿a-zA-Z]$/.test(matchedText);

    const invalidLeft = isWordBoundaryChar(prevChar);
    const invalidRight =
      isWordBoundaryChar(nextChar) || (!tokenEndsWithScale && isRightScaleChar(nextChar));

    if (invalidLeft || invalidRight) {
      continue;
    }

    const entry = entriesByToken.get(matchedText);
    if (!entry) {
      continue;
    }

    if (start > cursor) {
      appendSegment(out, { kind: "text", text: text.slice(cursor, start) });
    }
    appendSegment(out, { kind: "provenance", text: matchedText, entry });
    cursor = end;
  }

  if (cursor < text.length) {
    appendSegment(out, { kind: "text", text: text.slice(cursor) });
  }
}

/**
 * Splits report text into plain-text and clickable provenance segments while strictly
 * skipping fenced code blocks, inline code, and ISO date strings.
 */
export function segmentTextWithProvenance(
  text: string,
  entries: readonly ProvenanceEntry[],
): ProvenanceTextSegment[] {
  if (!text) {
    return [];
  }

  const entriesByToken = new Map<string, ProvenanceEntry>();
  for (const entry of entries) {
    const token = entry.token.trim();
    if (token && !entriesByToken.has(token)) {
      entriesByToken.set(token, entry);
    }
  }

  if (entriesByToken.size === 0) {
    return [{ kind: "text", text }];
  }

  const sortedTokens = [...entriesByToken.keys()].sort((a, b) => b.length - a.length);
  const tokenRegex = new RegExp(sortedTokens.map(escapeRegExp).join("|"), "g");

  const segments: ProvenanceTextSegment[] = [];
  PROTECTED_SPAN_RE.lastIndex = 0;
  let cursor = 0;
  let match: RegExpExecArray | null;

  while ((match = PROTECTED_SPAN_RE.exec(text)) !== null) {
    const start = match.index;
    const end = start + match[0].length;
    if (start > cursor) {
      annotatePlainText(text.slice(cursor, start), entriesByToken, tokenRegex, segments);
    }
    appendSegment(segments, { kind: "text", text: match[0] });
    cursor = end;
  }

  if (cursor < text.length) {
    annotatePlainText(text.slice(cursor), entriesByToken, tokenRegex, segments);
  }

  return segments;
}

export function parseNumericCell(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === "string") {
    const cleaned = value.trim().replace(/,/g, "").replace(/%$/, "");
    if (!cleaned) {
      return null;
    }
    const num = Number(cleaned);
    return Number.isFinite(num) ? num : null;
  }
  return null;
}

export function parseProvenanceSource(source: string): ParsedProvenanceSource {
  const trimmed = source.trim();
  const dotIdx = trimmed.indexOf(".");
  const objId = dotIdx > 0 ? trimmed.slice(0, dotIdx) : "";
  const rest = dotIdx > 0 ? trimmed.slice(dotIdx + 1) : trimmed;

  const colMatch = /^([A-Za-z0-9_]+)/.exec(rest);
  const column = colMatch ? colMatch[1] : "";

  const rowIndices: number[] = [];
  const bracketMatch = /\[(\d+(?:,\s*\d+)*)\]/.exec(rest);
  if (bracketMatch) {
    for (const part of bracketMatch[1].split(",")) {
      const idx = Number.parseInt(part.trim(), 10);
      if (Number.isInteger(idx) && idx >= 0 && !rowIndices.includes(idx)) {
        rowIndices.push(idx);
      }
    }
  }

  let derivation: string | null = null;
  if (rest.includes(".delta[")) {
    derivation = "delta";
  } else if (rest.includes(".pct_change[")) {
    derivation = "pct_change";
  } else if (rest.includes("/sum")) {
    derivation = "ratio_to_sum";
  } else if (rest.includes(".sum")) {
    derivation = "sum";
  } else if (rest.includes(".avg")) {
    derivation = "avg";
  }

  return { objId, column, rowIndices, derivation };
}

function isClose(a: number, b: number, absTol: number, relTol: number): boolean {
  if (!Number.isFinite(a) || !Number.isFinite(b)) {
    return false;
  }
  return Math.abs(a - b) <= Math.max(relTol * Math.max(Math.abs(a), Math.abs(b)), absTol);
}

function isPercentEntry(entry: ProvenanceEntry): boolean {
  return /(?:%|pp|pct)$/i.test(entry.token.trim()) || /(?:%|pp)/.test(entry.source);
}

function matchesDirect(
  cellValue: number,
  target: number,
  absTol: number,
  relTol: number,
): boolean {
  return isClose(cellValue, target, absTol, relTol);
}

function matchesPercentScaled(
  cellValue: number,
  target: number,
  absTol: number,
  relTol: number,
): boolean {
  // Cell stores ratio (0.125) while entry reports percentage (12.5): compare cell*100 vs target.
  if (isClose(cellValue * 100, target, absTol, relTol)) {
    return true;
  }
  // Cell stores percentage (12.5) while entry reports ratio (0.125): compare cell vs target*100.
  if (isClose(cellValue, target * 100, absTol, relTol)) {
    return true;
  }
  return false;
}

/**
 * Finds row indices in `rows` whose numeric cell value matches `entry` within tolerance
 * (`absTol=0.02`, `relTol=0.005`), supporting percentage `*100` / `/100` conversions and
 * derived-source row index fallback (e.g. `delta[0,3]`, `pct_change[1,4]%`).
 */
export function findMatchingRowIndices(
  rows: readonly DataRow[],
  entry: ProvenanceEntry,
  options: RowMatchOptions = {},
): number[] {
  if (rows.length === 0 || !Number.isFinite(entry.value)) {
    return [];
  }

  const absTol = options.absTol ?? DEFAULT_ABS_TOL;
  const relTol = options.relTol ?? DEFAULT_REL_TOL;
  const parsedSource = parseProvenanceSource(entry.source);
  const preferredCol = entry.column.trim() || parsedSource.column;
  const hasPreferredCol =
    Boolean(preferredCol) && rows.some((row) => Object.prototype.hasOwnProperty.call(row, preferredCol));

  const percentMode = isPercentEntry(entry);

  const scanRows = (matcher: (num: number) => boolean): number[] => {
    const matched: number[] = [];
    for (let idx = 0; idx < rows.length; idx += 1) {
      const row = rows[idx];
      if (hasPreferredCol) {
        const num = parseNumericCell(row[preferredCol]);
        if (num !== null && matcher(num)) {
          matched.push(idx);
        }
      } else {
        for (const value of Object.values(row)) {
          const num = parseNumericCell(value);
          if (num !== null && matcher(num)) {
            matched.push(idx);
            break;
          }
        }
      }
    }
    return matched;
  };

  if (percentMode) {
    const pctMatches = scanRows(
      (num) =>
        matchesDirect(num, entry.value, absTol, relTol) ||
        matchesPercentScaled(num, entry.value, absTol, relTol),
    );
    if (pctMatches.length > 0) {
      return pctMatches;
    }
  } else {
    const directMatches = scanRows((num) => matchesDirect(num, entry.value, absTol, relTol));
    if (directMatches.length > 0) {
      return directMatches;
    }
    const scaledMatches = scanRows((num) =>
      matchesPercentScaled(num, entry.value, absTol, relTol),
    );
    if (scaledMatches.length > 0) {
      return scaledMatches;
    }
  }

  // Fallback for derived metrics (e.g. delta[0,3], pct_change[1,4]%, [2]/sum%)
  if (parsedSource.rowIndices.length > 0) {
    return parsedSource.rowIndices.filter((idx) => idx >= 0 && idx < rows.length);
  }

  return [];
}
