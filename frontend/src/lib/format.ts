export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`;
}

export function formatPercent(part: number, whole: number): string {
  return whole === 0 ? "—" : `${((part / whole) * 100).toFixed(1)}%`;
}

export function pretty(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2) ?? "";
  } catch {
    return String(value);
  }
}

/** Parses "KEY=value" lines (one per line) into an object. */
export function parseKeyValueLines(text: string): {
  values: Record<string, string>;
  error?: string;
} {
  const values: Record<string, string> = {};
  for (const line of text.split("\n")) {
    if (line.trim() === "") continue;
    const index = line.indexOf("=");
    if (index <= 0) return { values, error: `Expected KEY=value, got "${line.trim().slice(0, 20)}"` };
    values[line.slice(0, index).trim()] = line.slice(index + 1);
  }
  return { values };
}
