// Real UsageSummary component in a browser; no provider or app fixture is used.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const entry = `
import React from "react";
import { createRoot } from "react-dom/client";
import { UsageSummary } from "./src/components/chat/usage-summary";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import en from "./src/locales/en-US.json";
import zh from "./src/locales/zh-CN.json";
import tw from "./src/locales/zh-TW.json";
import ja from "./src/locales/ja-JP.json";
i18n.use(initReactI18next).init({ lng: "en-US", resources: {
  "en-US": { translation: en }, "zh-CN": { translation: zh }, "zh-TW": { translation: tw }, "ja-JP": { translation: ja },
} });
window.changeLanguage = code => i18n.changeLanguage(code);
const call = { inputTokens: 1200, outputTokens: 300, lastInputTokens: 700, cacheReadTokens: 500, cacheUsageComplete: true };
const compact = { exact: true, inputTokens: 100, outputTokens: 10, totalTokens: 110, cacheReadTokens: 40, cacheWriteTokens: 5, requestCount: 1, cacheUsageComplete: true };
const compactUnknown = { exact: false, unavailableReason: "provider_usage_missing" };
const task = { scope: "task_total_context_usage", taskTotalAvailable: true, inputTokens: 4200, cumulativeInputTokens: 4200, cumulativeOutputTokens: 900, cacheReadTokens: 1800, cacheUsageComplete: true };
const scopedFallback = { scope: "task_total_context_usage", taskTotalAvailable: true, inputTokens: 77, outputTokens: 11 };
const incomplete = { inputTokens: 1200, cacheReadTokens: 500, cacheUsageComplete: false };
function Fixture() { return <main><UsageSummary usage={call} compactionUsage={compact}/><UsageSummary usage={task}/><UsageSummary usage={scopedFallback}/><UsageSummary usage={incomplete}/><UsageSummary/><UsageSummary compactionUsage={compactUnknown}/><UsageSummary usage={{ inputTokens: 0, outputTokens: 0, lastInputTokens: 0 }}/></main>; }
createRoot(document.getElementById("root")).render(<Fixture/>);
`;
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: entry }, bundle: true, write: false, format: "iife", jsx: "automatic" });
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await page.locator("[data-usage-summary]").first().waitFor();
  const summaries = page.locator("[data-usage-summary]");
  assert.equal(await summaries.count(), 7);
  for (let index = 0; index < 7; index += 1) await summaries.nth(index).locator("summary").click();
  assert.match(await summaries.nth(0).innerText(), /recorded this turn/);
  assert.match(await summaries.nth(0).innerText(), /Input\s*1,200/);
  assert.match(await summaries.nth(0).innerText(), /Cache read\s*500/);
  assert.match(await summaries.nth(0).innerText(), /42%/);
  assert.match(await summaries.nth(0).innerText(), /Last request input\s*700/);
  assert.match(await summaries.nth(0).innerText(), /pricing not configured/);
  assert.match(await summaries.nth(0).innerText(), /Compaction usage total/);
  assert.match(await summaries.nth(0).innerText(), /Input\s*100/);
  assert.match(await summaries.nth(0).innerText(), /Output\s*10/);
  assert.match(await summaries.nth(0).innerText(), /Cache read\s*40/);
  assert.match(await summaries.nth(0).innerText(), /Cache write\s*5/);
  assert.match(await summaries.nth(1).innerText(), /task total/);
  assert.match(await summaries.nth(1).innerText(), /Input\s*4,200/);
  assert.match(await summaries.nth(1).innerText(), /Cache read\s*1,800/);
  assert.match(await summaries.nth(2).innerText(), /Input\s*77/);
  assert.match(await summaries.nth(2).innerText(), /Output\s*11/);
  assert.match(await summaries.nth(3).innerText(), /incomplete/);
  for (const [locale, unknown] of [["en-US", "Unknown"], ["ja-JP", "不明"], ["zh-CN", "未知"], ["zh-TW", "未知"]]) {
    await page.evaluate(code => window.changeLanguage(code), locale);
    await summaries.nth(4).getByText(unknown, { exact: true }).first().waitFor();
    const compact = summaries.nth(5).locator("[data-compaction-usage-summary]");
    assert.ok((await compact.innerText()).includes(unknown));
    assert.equal(await summaries.nth(6).getByText("0", { exact: true }).count(), 3);
    if (locale === "en-US") assert.match(await compact.innerText(), /Partial/);
  }
  console.log("usage summary browser: real component call/task/unknown and pricing boundary passed");
} finally {
  await browser?.close();
}
