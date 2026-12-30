import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import { normalizeAgentRuntimeTimelineEvent } from "./src/lib/chat-streaming";
import { materializeRuntimeTimeline } from "./src/lib/chat-timeline-presentation";
import { buildDurableTimelineRows } from "./src/components/chat/conversation-timeline";
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import english from "./src/locales/en-US.json";
i18n.use(initReactI18next).init({lng:"en-US",resources:{"en-US":{translation:english}},interpolation:{escapeValue:false}});
const raw = [
 {id:"result",sequence:0,timestamp:"2026-01-01T00:00:02Z",kind:"tool_result",payload:{tool:"vrcforge_web_search",status:"completed",webSearch:{provider:"DeepSeek",count:2,sources:[{title:"Example source",url:"https://example.com/a"},{title:"Bad",url:"javascript:alert(1)"}]}}},
 {id:"failed",sequence:1,timestamp:"2026-01-01T00:00:03Z",kind:"tool_result",payload:{tool:"renamed_provider_search",webSearchTrusted:"provider_receipt_v1",status:"failed",webSearch:{provider:"OpenAI",sources:[]}}},
 {id:"plain",sequence:2,timestamp:"2026-01-01T00:00:04Z",kind:"tool_result",payload:{tool:"other_tool",status:"completed",summary:"ordinary result",webSearch:{provider:"OpenAI",count:1,sources:[{title:"Should not appear",url:"https://example.org"}]}}},
 {id:"local-search",sequence:3,timestamp:"2026-01-01T00:00:05Z",kind:"tool_result",payload:{tool:"vrcforge_web_search",callEventId:"local-search-call",status:"completed",webSearch:{provider:"OpenAI",count:1,sources:[{title:"Local result",url:"https://example.net"}]}}},
];
const live = raw.map(e => normalizeAgentRuntimeTimelineEvent(e)).filter(Boolean);
const archived = materializeRuntimeTimeline({timeline: raw});
for (const [id, events] of [["live", live], ["archive", archived]]) {
  createRoot(document.getElementById(id)).render(buildDurableTimelineRows(events, 1, [], {
    live: id === "live", processOpen: true,
  }));
}
` }, bundle: true, write: false, platform: "browser", format: "iife" });
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.setContent('<div id="live"></div><div id="archive"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const live = page.locator("#live");
  await live.getByRole("button", { name: "Searched the web" }).click();
  const search = live.locator("[data-native-web-search]");
  assert.equal(await search.count(), 2, "standalone completed and failed search results are shown");
  assert.match(await search.first().innerText(), /DeepSeek searched the web 2 times/);
  const links = search.locator("a");
  assert.equal(await links.count(), 1, "unsafe source URLs are discarded");
  assert.equal(await links.first().getAttribute("href"), "https://example.com/a");
  assert.equal(await links.first().getAttribute("rel"), "noreferrer");
  assert.equal(await search.nth(1).locator("a").count(), 0, "failed searches without sources render no links");
  assert.match(await search.nth(1).innerText(), /OpenAI web search failed/);
  assert.equal(await page.getByText("Should not appear").count(), 0, "ordinary tool payloads do not render native search metadata");
  const archive = page.locator("#archive");
  await archive.getByRole("button", { name: "Searched the web" }).click();
  assert.equal(await archive.locator("[data-native-web-search] a").count(), 1, "archive materialization preserves safe search sources");
} finally {
  await browser.close();
}
