import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { Composer } from "./src/components/chat/composer";
    import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
    import { buildContextUsageFromRuntime } from "./src/lib/conversation-utils";
    import i18n, { initializeI18n, setLocale } from "./src/i18n";

    const sample = {
      exact: true, lastInputTokens: 133280, peakInputTokens: 160000, model: "fixture-model", provider: "fixture",
      cumulativeInputTokens: 1000000, cacheReadTokens: 975900, requestCount: 10, cacheUsageRequestCount: 10,
      cacheUsageComplete: true, updatedAt: "2026-08-14T03:37:25Z",
      cacheStats: {
        steady: { inputTokens: 1000000, cacheReadTokens: 888000, requestCount: 10, coveredRequestCount: 10 },
        recent: { inputTokens: 400000, cacheReadTokens: 200000, requestCount: 4, coveredRequestCount: 3 },
        requests: [
          { ordinal: 9, inputTokens: 100000, cacheReadTokens: 80000 },
          { ordinal: 10, inputTokens: null, cacheReadTokens: null },
        ],
      },
    };
    function Fixture() {
      const [mode, setMode] = useState("empty");
      const [question, setQuestion] = useState(false);
      const [developerOptions, setDeveloperOptions] = useState(false);
      const [input, setInput] = useState("");
      const usage = mode === "empty" ? undefined : buildContextUsageFromRuntime(
        mode === "capacity only" ? undefined : sample,
        "fixture", mode === "new model" ? "another-fixture-model" : "fixture-model", undefined,
        i18n.t.bind(i18n), mode === "unknown capacity" ? undefined : 272000,
      );
      return <>
        {["capacity only", "measured", "unknown capacity", "new model"].map(next =>
          <button key={next} type="button" onClick={() => setMode(next)}>{next}</button>
        )}
        <button type="button" onClick={() => setQuestion(true)}>question mode</button>
        <button type="button" onClick={() => setDeveloperOptions(true)}>developer options</button>
        <button type="button" onClick={() => setDeveloperOptions(false)}>regular options</button>
        <Composer input={input} setInput={setInput} sending={false} questionPromptVisible={question}
          contextUsage={usage} developerOptionsEnabled={developerOptions} onSubmit={() => {}} onSwitchMode={() => {}} />
        <AppTooltipLayer />
      </>;
    }
    void initializeI18n().then(() => setLocale("en-US")).then(() => createRoot(document.getElementById("root")).render(<Fixture />));
  ` },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.setContent('<style>[data-context-meter]{display:flex;width:32px;height:32px}</style><main id="root"></main>');
  await page.addScriptTag({ content: fixture.outputFiles[0].text });
  await page.locator("form textarea").waitFor();
  const meter = page.locator("[data-context-meter]");
  const ringTrack = meter.locator("svg circle").first();
  const click = (name) => page.getByRole("button", { name, exact: true }).click();

  assert.equal(await meter.isVisible(), true, "a new conversation always displays the context ring");
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown");
  assert.equal(await meter.textContent(), "");
  assert.equal(await ringTrack.getAttribute("stroke-dasharray"), null, "the empty track is continuous");
  assert.equal(await meter.locator("[data-context-value]").count(), 0, "the empty ring has no filled arc");

  await click("capacity only");
  assert.equal(await meter.isVisible(), true);
  assert.equal(await meter.textContent(), "", "known capacity alone is not usage");

  await click("measured");
  assert.equal(await meter.locator("[data-cache-hit-badge]").count(), 0);
  assert.equal(await meter.getAttribute("data-context-percent"), "49");
  assert.equal(await meter.locator("[data-context-value]").getAttribute("stroke-dasharray"), "49 100");
  assert.match(await meter.getAttribute("aria-label"), /49% used/);
  await meter.hover();
  const popup = page.getByRole("tooltip").filter({ hasText: "Context window" });
  await popup.waitFor();
  assert.deepEqual((await popup.innerText()).split("\n"), [
    "Context window",
    "49% used",
    "Used 133,280 / 272,000 tokens",
    "Cache hit rate (all requests): 97.59%",
  ]);

  await click("developer options");
  assert.equal(await meter.locator("[data-cache-hit-badge]").innerText(), "88.8%", "steady cache rate is visible next to the occupancy ring");
  assert.equal(await meter.getAttribute("data-cache-hit-percent"), "88.8");
  await meter.hover();
  await popup.waitFor();
  assert.ok((await popup.innerText()).includes("Cache hit rate (steady): 88.8%"));
  assert.match(await popup.innerText(), /Recent window: 50% \(reported for 3 of 4 requests\)/);
  assert.match(await popup.innerText(), /This turn: 80% \(1 of 2 requests reported\)/);
  assert.match(await popup.innerText(), /Request 9 cache hit: 80%/);
  assert.match(await popup.innerText(), /Request 10 cache hit: unknown/);
  await click("regular options");
  await meter.hover();
  await popup.waitFor();
  assert.doesNotMatch(await popup.innerText(), /Request 9/);
  await click("developer options");

  await click("question mode");
  assert.equal(await meter.locator("[data-cache-hit-badge]").innerText(), "88.8%", "question mode keeps the steady cache badge");
  assert.equal(await meter.getAttribute("data-context-percent"), "49", "question mode shows the same usage");

  await click("unknown capacity");
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown");
  assert.equal(await meter.locator("[data-cache-hit-badge]").innerText(), "88.8%", "context occupancy remains independent from cache rate");
  assert.equal(await ringTrack.getAttribute("stroke-dasharray"), null, "unknown capacity also has a continuous track");

  await click("new model");
  assert.equal(await meter.isVisible(), true);
  assert.equal(await meter.getAttribute("data-context-percent"), "unknown", "usage from another model is not reused");
  assert.equal(await meter.getAttribute("data-cache-hit-percent"), "unknown", "cache badge is also model-scoped");
  console.log("PASS Composer keeps an always-visible ring with tooltip-only usage details");
} finally {
  await browser.close();
}
