import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "./api/http";

export const counters = ["totalTokens", "inputTokens", "cacheReadTokens", "cacheWriteTokens", "outputTokens", "reasoningTokens"] as const;
export type Counter = typeof counters[number];
type Totals = Partial<Record<Counter, number>> & { missing: Counter[]; cacheComplete: boolean; requests: number };
export type Bucket = Totals & { date: string; model: string | null };
export type History = {
  today: string;
  partial: boolean;
  timingPartial: boolean;
  longestMs: number | null;
  buckets: Bucket[];
};

export function fetchUsage(endpoint: string, signal: AbortSignal): Promise<History> {
  return hasTauriInternals() ? invokeTauriWithAbort("fetch_usage", {}, signal)
    : requestJson(endpoint + "/api/app/settings/usage", { signal });
}

// Keys already denote local civil dates. Use UTC solely for calendar arithmetic.
export function shift(day: string, delta: number) {
  const date = new Date(day);
  date.setUTCDate(date.getUTCDate() + delta);
  return date.toISOString().slice(0, 10);
}

export function sum(rows: Totals[]): Totals {
  const result: Totals = { missing: [], cacheComplete: true, requests: 0 };
  for (const row of rows) {
    result.requests += row.requests;
    result.cacheComplete &&= row.cacheComplete;
    for (const key of counters) {
      if (row[key] != null) result[key] = (result[key] ?? 0) + row[key];
      if (row.missing.includes(key) && !result.missing.includes(key)) result.missing.push(key);
    }
  }
  return result;
}

export function group(rows: Bucket[], field: "date" | "model") {
  const groups = new Map<string, Bucket[]>();
  for (const row of rows) {
    const key = row[field] ?? "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(row);
  }
  return Array.from(groups, ([key, values]) => ({ key, ...sum(values) }));
}

export function summarize(rows: Bucket[], today: string) {
  const daily = group(rows, "date").sort((a, b) => a.key.localeCompare(b.key));
  let longest = 0, current = 0, active = 0, previous = "";
  let peak: typeof daily[number] | undefined;
  for (const day of daily) {
    if (day.totalTokens == null) continue;
    if (!peak || day.totalTokens > peak.totalTokens!) peak = day;
    if (day.totalTokens <= 0) continue;
    active++;
    current = previous && shift(previous, 1) === day.key ? current + 1 : 1;
    longest = Math.max(longest, current);
    previous = day.key;
  }
  return { ...sum(daily), peak, active, longest, current: previous === today ? current : 0 };
}

export type View = "daily" | "weekly" | "cumulative";
export type Point = Totals & { start: string; end: string; column: number; row: number };

export function calendar(history: History, year: number, view: View) {
  const first = year + "-01-01";
  const last = year + "-12-31";
  const offset = (new Date(first).getUTCDay() + 6) % 7;
  const daily = new Map(group(history.buckets, "date").map(day => [day.key, day]));
  const points: Point[] = [];
  let running = sum(history.buckets.filter(b => b.date < first));
  for (let date = first, i = offset; date <= last; date = shift(date, 1), i++) {
    const day = daily.get(date) ?? sum([]);
    const column = Math.floor(i / 7);
    const row = i % 7;
    if (view === "weekly" && row && points.length) {
      const week = points[points.length - 1];
      Object.assign(week, sum([week, day]), { end: date });
    } else if (view === "cumulative") {
      if (date > history.today) break;
      running = sum([running, day]);
      points.push({ ...running, start: "", end: date, column, row });
    } else {
      points.push({ ...day, start: date, end: date, column, row });
    }
  }
  return points;
}

export function compact(value: number, locale: string) {
  return new Intl.NumberFormat(locale, { notation: "compact", maximumFractionDigits: 1 }).format(value);
}

export function duration(ms: number | null, locale: string) {
  if (ms == null) return "—";
  const units = [["day", 86400000], ["hour", 3600000], ["minute", 60000], ["second", 1000], ["millisecond", 1]] as const;
  const parts = [];
  for (const [unit, size] of units) {
    const count = Math.floor(ms / size);
    if (count || (size === 1 && !parts.length)) {
      parts.push(new Intl.NumberFormat(locale, { style: "unit", unit, unitDisplay: "short" }).format(count));
      ms %= size;
      if (parts.length === 2 || size <= 1000) break;
    }
  }
  return parts.join(" ");
}
