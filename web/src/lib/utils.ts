import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

export function splitListInput(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function parseRlsText(raw: string): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const segment of raw.split(/[;\n]+/)) {
    const trimmed = segment.trim();
    const eqIdx = trimmed.indexOf("=");
    if (!trimmed || eqIdx <= 0) continue;
    const key = trimmed.slice(0, eqIdx).trim();
    const values = trimmed
      .slice(eqIdx + 1)
      .split(/[,，]/)
      .map((v) => v.trim())
      .filter(Boolean);
    if (key && values.length > 0) {
      out[key] = Array.from(new Set([...(out[key] ?? []), ...values]));
    }
  }
  return out;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
}
