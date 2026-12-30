/**
 * UTF-8 BOM RFC-4180 CSV builder and browser download helper.
 */

import { formatValue } from "./format";
import type { ColumnDisplayMeta } from "./types";

const UTF8_BOM = "\uFEFF";

export function escapeCsvCell(raw: string): string {
  if (/[",\r\n]/.test(raw)) {
    return `"${raw.replace(/"/g, '""')}"`;
  }
  return raw;
}

export function buildCsvContent(
  columns: ColumnDisplayMeta[],
  rows: Array<Record<string, unknown>>,
  valueLabels?: Record<string, Record<string, string>>,
): string {
  const headerLine = columns
    .map((col) => escapeCsvCell(col.display_name || col.key))
    .join(",");

  const dataLines = rows.map((row) =>
    columns
      .map((col) => {
        const raw = row[col.key];
        if (raw === null || raw === undefined) {
          return "";
        }
        const formatted = formatValue(raw, col.unit, valueLabels?.[col.key]);
        return escapeCsvCell(formatted === "—" ? "" : formatted);
      })
      .join(","),
  );

  return `${UTF8_BOM}${[headerLine, ...dataLines].join("\r\n")}`;
}

export function downloadCsv(
  filename: string,
  columns: ColumnDisplayMeta[],
  rows: Array<Record<string, unknown>>,
  valueLabels?: Record<string, Record<string, string>>,
): void {
  const safeName = filename.endsWith(".csv") ? filename : `${filename}.csv`;
  const csvText = buildCsvContent(columns, rows, valueLabels);
  const blob = new Blob([csvText], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = safeName;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
}
