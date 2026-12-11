import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import { build } from "esbuild";

const bundle = await build({ entryPoints: ["src/lib/conversation-utils.ts"], bundle: true, write: false, format: "esm", platform: "node" });
const { buildChatContextUsage, buildContextUsageFromRuntime } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
const translations = JSON.parse(readFileSync("src/locales/en-US.json", "utf8"));
const t = (key, values = {}) => {
  const text = key.split(".").reduce((value, part) => value?.[part], translations) || key;
  return text.replace(/\{\{(\w+)\}\}/g, (_match, name) => String(values[name] ?? name));
};
const compiled = ts.transpileModule(readFileSync("src/components/chat/composer.tsx", "utf8"), {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
}).outputText;
const jsx = (type, props) => ({ type, props });
const exports = {};
new Function("exports", "require", compiled)(exports, (name) => {
  if (name === "react/jsx-runtime") return { jsx, jsxs: jsx };
  if (name.endsWith("/i18n")) return { t };
  if (name.endsWith("/utils")) return { cn: (...values) => values.filter(Boolean).join(" "), formatCount: String };
  return {};
});
const base = { exact: true, inputTokens: 1000, totalTokens: 1100, peakInputTokens: 600, lastInputTokens: 400,
  requestCount: 2, cacheUsageRequestCount: 2, cacheUsageComplete: true, cacheReadTokens: 250 };
function render(changes = {}) {
  const usage = buildContextUsageFromRuntime({ ...base, ...changes }, "fixture", "fixture", undefined, t, 2000);
  return { usage, meter: exports.ContextUsageMeter({ usage }) };
}
function nodes(node) {
  if (Array.isArray(node)) return node.flatMap(nodes);
  return node && typeof node === "object" ? [node, ...nodes(node.props?.children)] : [];
}

test("completed compaction immediately displays estimated occupancy until measured usage arrives", () => {
  const compaction = { generation: "compact-1", status: "applied", afterTokens: 400, provider: "fixture", model: "fixture" };
  const read = (usage, state = compaction, capacity = 2000, model = "fixture") =>
    buildChatContextUsage(usage, { compaction: state }, "fixture", model, undefined, t, capacity);
  const estimated = read(undefined);
  assert.equal(estimated.used, 400);
  assert.equal(estimated.exact, false);
  assert.equal(estimated.cacheHitRatio, undefined);
  const meter = exports.ContextUsageMeter({ usage: estimated });
  assert.equal(meter.props["data-context-percent"], "20");
  assert.equal(nodes(meter).find((node) => "data-context-value" in node.props).props.strokeDasharray, "20 100");
  assert.match(meter.props["aria-label"], /Estimated 20% used/);
  assert.match(meter.props["aria-label"], /Used ≈400 \/ 2000 tokens/);
  assert.match(exports.ContextUsageMeter({ usage: read(undefined, compaction, 0) }).props["aria-label"], /Used ≈400 \/ — tokens/);
  assert.equal(read(base).source, "provider_usage");
  assert.equal(read(base).used, 400);
  assert.equal(read(undefined, { ...compaction, status: "failed" }).source, "unavailable");
  assert.equal(read(undefined, compaction, 2000, "different-model").source, "unavailable");
});

test("switching models never reuses another model's occupancy or cache rate", () => {
  assert.equal(buildContextUsageFromRuntime({ ...base, provider: "chatgpt", model: "old" }, "chatgpt", "new", undefined, t), undefined);
  assert.equal(buildContextUsageFromRuntime({ ...base, provider: "other", model: "new" }, "chatgpt", "new", undefined, t), undefined);
  const usage = buildContextUsageFromRuntime({ ...base, provider: "chatgpt", model: "new" }, "chatgpt", "new", { contextWindow: 2000 }, t);
  assert.equal(usage.limit, 2000);
  assert.equal(usage.limitKnown, true);
});

test("known capacity remains visible when the provider omits usage", () => {
  const usage = buildContextUsageFromRuntime(undefined, "fixture", "fixture", undefined, t, 2000);
  assert.equal(usage.used, 0);
  assert.equal(usage.limit, 2000);
  assert.equal(usage.limitKnown, true);
  assert.equal(usage.exact, false);
  const meter = exports.ContextUsageMeter({ usage });
  assert.match(meter.props["aria-label"], /No usage data yet\nUsed — \/ 2000 tokens/);
  assert.equal(meter.props["data-context-percent"], "unknown");
  assert.equal(nodes(meter).some((node) => "data-context-value" in node.props), false);
});

test("mismatched usage never leaks old occupancy but retains current capacity", () => {
  const usage = buildContextUsageFromRuntime({ ...base, provider: "other", model: "old" }, "fixture", "fixture", undefined, t, 2000);
  assert.equal(usage.used, 0);
  assert.equal(usage.limit, 2000);
  assert.equal(usage.exact, false);
  assert.match(usage.label, /Capacity 2,000/);
});

test("complete cache uses cumulative input while the tooltip shows current occupancy", () => {
  const { usage, meter } = render();
  assert.equal(usage.cacheHitRatio, 0.25);
  assert.equal(usage.used, 400);
  assert.equal(meter.props["data-context-percent"], "20");
  assert.equal(nodes(meter).find((node) => "data-context-value" in node.props).props.strokeDasharray, "20 100");
  assert.deepEqual(meter.props["aria-label"].split("\n"), [
    "20% used",
    "Used 400 / 2000 tokens",
    "Cache hit rate (all requests): 25%",
  ]);
  assert.equal(meter.props.title, undefined, "custom hover must not also request a native tooltip");
});

test("waiting for the first request keeps the previous turn's measured usage", () => {
  const cached = { ...base, provider: "fixture", model: "fixture" };
  const pending = { snapshotSequence: 1, contextLimit: 2000 };
  const view = (snapshot) => buildChatContextUsage(snapshot, { contextUsageCache: cached },
    "fixture", "fixture", undefined, t, 2000);
  const usage = view(pending);
  assert.equal(usage.used, cached.lastInputTokens);
  assert.equal(usage.cacheHitRatio, 0.25);
  assert.equal(usage.previousTurn, true);
  assert.equal(view({ ...pending, requestCount: 1, exact: false }).source, "unavailable");
  assert.equal(view({ ...pending, ...base, lastInputTokens: 500 }).used, 500);
});

test("a compacted live window uses its host budget and does not reuse earlier occupancy", () => {
  const cached = { ...base, contextLimit: 2000 };
  const snapshot = { snapshotSequence: 3, windowId: "compacted", requestCount: 2,
    cumulativeInputTokens: 1000, exact: false, workBudgetTokens: 2000 };
  const view = (usage) => buildChatContextUsage(usage, { contextUsageCache: cached }, "fixture", "fixture", undefined, t, 3000);
  const waiting = view(snapshot);
  assert.equal(waiting.source, "unavailable");
  assert.equal(waiting.limitKnown, false);
  const active = view({ ...snapshot, snapshotSequence: 4, lastUsageExact: true, lastInputTokens: 200,
    updatedAt: "2026-08-14T03:37:25Z" });
  assert.equal(active.used, 200);
  assert.equal(active.exact, true);
  const meter = exports.ContextUsageMeter({ usage: active });
  assert.equal(meter.props["data-context-percent"], "unknown");
  assert.deepEqual(meter.props["aria-label"].split("\n"), [
    "unknown limit",
    "Used 200 / — tokens",
    "Cache hit rate: unknown",
  ]);
  const known = view({ ...snapshot, snapshotSequence: 5, workBudgetTokens: undefined, contextLimit: 1000,
    lastUsageExact: true, lastInputTokens: 200 });
  assert.equal(known.ratio, 0.2);
  assert.match(exports.ContextUsageMeter({ usage: { ...known, previousTurn: true } }).props["aria-label"], /20% used \(Previous turn\)/);
});

test("explicit zero is a valid rate", () => {
  const { usage, meter } = render({ cacheReadTokens: 0 });
  assert.equal(usage.cacheHitRatio, 0);
  assert.match(meter.props["aria-label"], /Cache hit rate \(all requests\): 0%/);
});

test("steady cache badge uses weighted session stats and exposes partial coverage", () => {
  const stats = {
    steady: { inputTokens: 1000, cacheReadTokens: 900, requestCount: 5, coveredRequestCount: 4 },
    recent: { inputTokens: 500, cacheReadTokens: 250, requestCount: 3, coveredRequestCount: 2 },
    requests: [
      { ordinal: 1, inputTokens: 100, cacheReadTokens: 50 },
      { ordinal: 2, inputTokens: null, cacheReadTokens: null },
    ],
  };
  const usage = buildContextUsageFromRuntime({ ...base, cacheStats: stats }, "fixture", "fixture", undefined, t, 2000);
  const meter = exports.ContextUsageMeter({ usage, developerOptionsEnabled: true });
  assert.equal(meter.props["data-cache-hit-percent"], "90");
  assert.equal(nodes(meter).find((node) => "data-cache-hit-badge" in node.props).props.children, "90%");
  assert.match(meter.props["aria-label"], /Cache hit rate \(steady\): 90%/);
  assert.match(meter.props["aria-label"], /4 of 5/);
  assert.match(meter.props["aria-label"], /Request 1 cache hit: 50%/);
  assert.match(meter.props["aria-label"], /Request 2 cache hit: unknown/);
  const plain = exports.ContextUsageMeter({ usage, developerOptionsEnabled: false });
  assert.doesNotMatch(plain.props["aria-label"], /Request 1/);
  assert.equal(nodes(plain).some((node) => "data-cache-hit-badge" in node.props), false);
});

test("cache statistics preserve real zero and unknown values without manufacturing a rate", () => {
  const zero = buildContextUsageFromRuntime({ ...base, cacheStats: {
    steady: { inputTokens: 1000, cacheReadTokens: 0, requestCount: 2, coveredRequestCount: 2 },
    recent: { inputTokens: 0, cacheReadTokens: 0, requestCount: 0, coveredRequestCount: 0 },
    requests: [],
  } }, "fixture", "fixture", undefined, t, 2000);
  const zeroMeter = exports.ContextUsageMeter({ usage: zero, developerOptionsEnabled: true });
  assert.equal(zeroMeter.props["data-cache-hit-percent"], "0");
  assert.equal(nodes(zeroMeter).find((node) => "data-cache-hit-badge" in node.props).props.children, "0%");
  const missing = buildContextUsageFromRuntime({ ...base, cacheStats: {
    steady: { inputTokens: 0, cacheReadTokens: 0, requestCount: 2, coveredRequestCount: 0 },
    recent: { inputTokens: 0, cacheReadTokens: 0, requestCount: 0, coveredRequestCount: 0 }, requests: [],
  } }, "fixture", "fixture", undefined, t, 2000);
  assert.equal(exports.ContextUsageMeter({ usage: missing, developerOptionsEnabled: true }).props["data-cache-hit-percent"], "unknown");
});

test("cache rate preserves up to two decimal places", () => {
  for (const [cacheReadTokens, percent] of [[448, "4.48"], [9448, "94.48"], [450, "4.5"]]) {
    const { meter } = render({ inputTokens: 10000, cacheReadTokens });
    assert.ok(meter.props["aria-label"].includes(`Cache hit rate (all requests): ${percent}%`));
  }
});

test("legacy missing cache information stays unknown", () => {
  const { usage, meter } = render({ cacheReadTokens: undefined, cacheUsageComplete: undefined, cacheUsageRequestCount: undefined });
  assert.equal(usage.cacheHitRatio, undefined);
  assert.match(meter.props["aria-label"], /Cache hit rate: unknown/);
});

test("partial, mismatched, malformed, and zero denominator data never show a rate", () => {
  for (const changes of [
    { cacheUsageComplete: false }, { cacheUsageComplete: undefined },
    { cacheUsageRequestCount: 1 }, { cacheUsageRequestCount: undefined },
    { requestCount: 0, cacheUsageRequestCount: 0 }, { requestCount: 1.5, cacheUsageRequestCount: 1.5 },
    { inputTokens: 0, cacheReadTokens: 0 }, { inputTokens: undefined },
    { inputTokens: NaN }, { inputTokens: Infinity }, { inputTokens: -1 },
    { cacheReadTokens: undefined }, { cacheReadTokens: NaN }, { cacheReadTokens: -1 },
    { cacheReadTokens: 1001 }, { exact: false },
  ]) {
    const { usage, meter } = render(changes);
    assert.equal(usage.cacheHitRatio, undefined, JSON.stringify(changes));
    assert.match(meter.props["aria-label"], /Cache hit rate: incomplete data/);
    assert.doesNotMatch(meter.props["aria-label"], /Cache hit rate \(all requests\): .*%/);
  }
});

test("component rejects invalid ratios in cached sessions", () => {
  for (const ratio of [NaN, Infinity, -0.1, 1.1]) {
    const { usage } = render();
    const meter = exports.ContextUsageMeter({ usage: { ...usage, cached: true, cacheHitRatio: ratio } });
    assert.match(meter.props["aria-label"], /incomplete data/);
    assert.doesNotMatch(meter.props["aria-label"], /Cache hit rate \(all requests\): .*%/);
  }
});

test("all supported locales explain cache rate and unavailable states", () => {
  for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
    const chat = JSON.parse(readFileSync(`src/locales/${locale}.json`, "utf8")).chat;
    assert.match(chat.contextCacheHitRate, /\{\{percent\}\}/);
    assert.match(chat.contextCacheSteadyHitRate, /\{\{percent\}\}/);
    assert.ok(chat.contextCacheRecentHitRate);
    assert.ok(chat.contextCacheRequestRate);
    assert.ok(chat.contextCacheHitRateIncomplete);
    assert.ok(chat.contextCacheHitRateUnknown);
  }
});
