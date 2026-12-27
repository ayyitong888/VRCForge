import { ChevronDown, ChevronLeft, ChevronRight } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { calendar, compact, counters, duration, fetchUsage, group, shift, summarize,
  type Bucket, type History, type Point, type View } from "../../lib/usage";
import { Card } from "../ui/card";

function dateLabel(day: string, locale: string, year = true) {
  return new Date(day).toLocaleDateString(locale, {
    year: year ? "numeric" : undefined, month: "short", day: "numeric", timeZone: "UTC",
  });
}

function Summary({ history }: { history: History }) {
  const { t, i18n: { language } } = useTranslation();
  const stats = summarize(history.buckets, history.today);
  const days = (n: number) => stats.totalTokens == null ? "—" :
    new Intl.NumberFormat(language, { style: "unit", unit: "day", unitDisplay: "short" }).format(n);
  const tokens = (n?: number) => n == null ? "—" : compact(n, language);
  const items = [
    [t("usage.total"), tokens(stats.totalTokens), stats.totalTokens?.toLocaleString(language)],
    [t("usage.peak"), tokens(stats.peak?.totalTokens), stats.peak && dateLabel(stats.peak.key, language) + " · " + stats.peak.totalTokens?.toLocaleString(language)],
    [t("usage.duration"), duration(history.longestMs, language), history.longestMs == null ? undefined : history.longestMs.toLocaleString(language) + " ms"],
    [t("usage.best"), days(stats.longest)],
    [t("usage.current"), days(stats.current), t("usage.streakHint")],
  ];
  return <Card className="usage-summary mt-6 bg-card/85">
    {items.map(([label, value, title]) => <div key={label} title={title}>
      <strong>{value}</strong><span>{label}</span>
    </div>)}
  </Card>;
}

function Details({ rows, today }: { rows: Bucket[]; today: string }) {
  const { t, i18n: { language } } = useTranslation();
  const stats = summarize(rows, today);
  const models = group(rows, "model").sort((a, b) => (b.totalTokens ?? -1) - (a.totalTokens ?? -1));
  const rate = stats.cacheComplete && stats.inputTokens && stats.cacheReadTokens != null
    ? (stats.cacheReadTokens / stats.inputTokens).toLocaleString(language, { style: "percent", maximumFractionDigits: 2 }) : "—";
  const partial = " · " + t("chat.usageSummaryPartial");
  if (!rows.length) return <p className="py-3">{t("usage.empty")}</p>;
  return <>
    <dl className="usage-values">
      {counters.map(key => <div key={key}><dt>{t("usage." + key)}</dt>
        <dd>{stats[key] == null ? "—" : stats[key].toLocaleString(language) + (stats.missing.includes(key) ? partial : "")}</dd></div>)}
      <div><dt>{t("usage.requests")}</dt><dd>{stats.requests.toLocaleString(language)}</dd></div>
      <div><dt>{t("usage.hit")}</dt><dd>{rate}</dd></div>
      <div><dt>{t("usage.active")}</dt><dd>{stats.totalTokens == null ? "—" : stats.active}</dd></div>
      <div><dt>{t("usage.peakDate")}</dt><dd>{stats.peak ? dateLabel(stats.peak.key, language) : "—"}</dd></div>
    </dl>
    <h3 className="mb-1 font-medium text-foreground">{t("usage.models")}</h3>
    <ol>{models.map(model => <li key={model.key} className="flex justify-between gap-3 py-1">
      <span className="break-all">{model.key || t("usage.unknown")}</span>
      <span>{model.totalTokens == null ? "—" : model.totalTokens.toLocaleString(language) + (model.missing.includes("totalTokens") ? partial : "")}</span>
    </li>)}</ol>
  </>;
}

function Activity({ history }: { history: History }) {
  const { t, i18n: { language } } = useTranslation();
  const thisYear = Number(history.today.slice(0, 4));
  const firstYear = history.buckets.reduce((y, b) => Math.min(y, Number(b.date.slice(0, 4))), thisYear);
  const [year, setYear] = useState(thisYear);
  const [view, setView] = useState<View>("daily");
  const [range, setRange] = useState<number | string | null>(null);
  const [tip, setTip] = useState<{ index: number; x: number; y: number }>();
  const points = useMemo(() => calendar(history, year, view), [history, year, view]);
  const levels = [...new Set(points.flatMap(p => p.totalTokens ? [p.totalTokens] : []))].sort((a, b) => a - b);
  const largest = levels[levels.length - 1] || 1;
  const daily = view === "daily";
  const selected = typeof range === "string" ? points.find(point => point.end === range) : null;
  const start = selected ? selected.start : typeof range === "number" && range ? shift(history.today, 1 - range) : "";
  const end = selected?.end ?? history.today;
  const label = (point: Point, full: boolean) => {
    const date = dateLabel(point.end, language, full);
    return !point.start ? t("usage.until", { date }) : point.start === point.end ? date :
      dateLabel(point.start, language, full) + " – " + date;
  };
  const amount = (point: Point, full: boolean) => point.totalTokens == null ?
    point.requests ? t("usage.unknown") : t("usage.empty") :
    t("usage.tokens", { value: full ? point.totalTokens.toLocaleString(language) : compact(point.totalTokens, language) })
      + (point.missing.includes("totalTokens") ? " · " + t("chat.usageSummaryPartial") : "");
  const cellLabels = useMemo(() => points.map(point => label(point, true) + " · " + amount(point, true)), [points, language, t]);
  const show = (button: HTMLElement, index: number) => {
    const rect = button.getBoundingClientRect();
    setTip({ index, x: Math.max(100, Math.min(innerWidth - 100, rect.left + rect.width / 2)), y: rect.top });
  };
  const reset = () => { setRange(null); setTip(undefined); };
  const hovered = tip && points[tip.index];
  const jan = Date.UTC(year, 0);
  const offset = (new Date(jan).getUTCDay() + 6) % 7;
  const days = (Date.UTC(year + 1, 0) - jan) / 86400000;
  const cols = view === "cumulative" ? days : Math.ceil((days + offset) / 7);
  const columns = { gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` };
  const partial = history.partial || history.timingPartial || history.buckets.some(b => b.missing.includes("totalTokens"));
  return <Card className="usage-activity mt-5 bg-card/85 p-4 sm:p-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold text-foreground">{t("usage.activity")}</h2>
      <div className="usage-tabs">{(["daily", "weekly", "cumulative"] as const).map(mode =>
        <button key={mode} type="button" aria-pressed={view === mode} onClick={() => { reset(); setView(mode); }}>{t("usage." + mode)}</button>)}</div>
    </div>
    <div className="usage-scroll app-scrollbar" onScroll={() => setTip(undefined)}>
      <div className="usage-chart">
        <div className={"usage-grid " + view} style={columns}
          onMouseLeave={() => setTip(undefined)} onBlur={() => setTip(undefined)}>
          {points.map((point, index) => {
            const level = point.totalTokens ? Math.ceil(5 * (1 + levels.indexOf(point.totalTokens)) / levels.length) : 0;
            return <button type="button" key={point.end} data-day={point.end} data-level={level}
              aria-label={cellLabels[index]} aria-pressed={selected === point}
              tabIndex={(selected ? selected === point : index === 0) ? 0 : -1}
              style={daily ? { gridColumn: point.column + 1, gridRow: point.row + 1 } : undefined}
              onMouseEnter={e => show(e.currentTarget, index)} onFocus={e => show(e.currentTarget, index)}
              onClick={() => setRange(selected === point ? null : point.end)}
              onKeyDown={e => {
                if (e.key === "Escape") { reset(); return; }
                const step = daily ? 7 : 1;
                const move: Record<string, number> = { ArrowRight: step, ArrowLeft: -step, ArrowDown: 1, ArrowUp: -1, Home: -index, End: points.length - 1 - index };
                if (!(e.key in move)) return;
                e.preventDefault();
                const next = e.currentTarget.parentElement?.children[index + move[e.key]];
                if (next instanceof HTMLElement) next.focus();
              }}>
              {!daily && <span style={{ height: (point.totalTokens ?? 0) / largest * 100 + "%" }} />}
            </button>;
          })}
        </div>
        <div className={"usage-months " + view} style={columns}>{Array.from({ length: 12 }, (_, i) => {
          const first = Date.UTC(year, i);
          const day = (first - jan) / 86400000;
          const column = view === "cumulative" ? day : Math.floor((day + offset) / 7);
          return <span key={i} style={{ gridColumn: column + 1, gridRow: 1 }}>
            {new Date(first).toLocaleDateString(language, { month: "short", timeZone: "UTC" })}
          </span>;
        })}</div>
      </div>
    </div>
    {tip && hovered && <div className="usage-tip" role="tooltip" style={{ left: tip.x, top: tip.y }}>
      {label(hovered, false)}<br />{amount(hovered, false)}
    </div>}
    <div className="mt-3 flex items-center justify-between gap-2 text-xs">
      <div className="flex items-center gap-1">
        <button type="button" aria-label={t("usage.previous")} disabled={year <= firstYear} onClick={() => { reset(); setYear(year - 1); }}><ChevronLeft size={16} /></button>
        {year}
        <button type="button" aria-label={t("usage.next")} disabled={year >= thisYear} onClick={() => { reset(); setYear(year + 1); }}><ChevronRight size={16} /></button>
      </div>
      <button type="button" className="flex items-center gap-1" aria-expanded={range !== null} onClick={() => setRange(range === null ? 0 : null)}>
        {t("usage.details")}<ChevronDown size={15} className={range !== null ? "rotate-180" : ""} />
      </button>
    </div>
    {partial || !history.buckets.length ? <p className="mt-2 text-xs" role="status">{t(partial ? "usage.partial" : "usage.empty")}</p> : null}
    {range !== null && <div className="mt-3 border-t border-border pt-3 text-sm" data-usage-details>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong className="font-medium text-foreground">{selected ? label(selected, true) : t("usage.details")}</strong>
        <div className="usage-tabs">{[7, 30, 90, 0].map(days => <button type="button" key={days} aria-pressed={range === days}
          onClick={() => setRange(days)}>{days ? t("usage.range", { days }) : t("usage.all")}</button>)}</div>
      </div>
      <Details rows={history.buckets.filter(b => b.date >= start && b.date <= end)} today={history.today} />
      <p className="mt-3 text-xs leading-relaxed">{t("usage.hint")} {t("usage.streakHint")}</p>
    </div>}
  </Card>;
}

// Settings is unmounted on navigation. Keep one view for this renderer only.
let lastUsage: { endpoint: string; history: History } | undefined;

export function UsageSettings({ endpoint }: { endpoint: string }) {
  const { t } = useTranslation();
  const [snapshot, setSnapshot] = useState(lastUsage);
  const history = snapshot?.endpoint === endpoint ? snapshot.history : undefined;
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setStatus("loading");
    fetchUsage(endpoint, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      lastUsage = { endpoint, history: result };
      setSnapshot(lastUsage);
      setStatus("ready");
    }).catch(() => { if (!controller.signal.aborted) setStatus("failed"); });
    return () => controller.abort();
  }, [endpoint, retry]);
  return <section data-settings-panel="usage" aria-busy={status === "loading"}>
    <div className="flex flex-wrap items-center gap-3">
      <h1 className="text-xl font-semibold text-foreground">{t("settings.navUsage")}</h1>
      {status === "loading" && history &&
        <span role="status" className="text-sm text-muted-foreground">{t("workspace.refreshing")}</span>}
      {status === "failed" &&
        <button type="button" className="text-sm text-destructive" onClick={() => setRetry(retry + 1)}>{t("usage.retry")}</button>}
    </div>
    {history ? <><Summary history={history} /><Activity key={history.today.slice(0, 4)} history={history} /></> :
      status === "loading" && <p role="status" className="mt-6 text-sm text-muted-foreground">{t("usage.loading")}</p>}
  </section>;
}
