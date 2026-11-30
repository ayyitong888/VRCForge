import assert from "node:assert/strict";
import { createServer } from "node:http";
import { build } from "esbuild";
import { chromium } from "playwright";

const entry = `
import { createRoot } from "react-dom/client";
import { UsageSummary } from "./src/components/chat/usage-summary";
import { initializeI18n, setLocale } from "./src/i18n";

const usage = {
  exact: true, partial: true, inputTokens: 100, outputTokens: 10, totalTokens: 110,
  cacheReadTokens: 40, cacheWriteTokens: 5, requestCount: 2,
  cacheCoverage: { read: { complete: true }, write: { complete: true } },
};
void initializeI18n()
  .then(() => setLocale(new URLSearchParams(location.search).get("locale")))
  .then(() => createRoot(document.getElementById("root")).render(<UsageSummary compactionUsage={usage}/>));
`;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: entry },
  bundle: true, write: false, format: "iife", jsx: "automatic",
});
const server = createServer((request, response) => {
  if (request.url === "/fixture.js") {
    response.writeHead(200, { "content-type": "text/javascript" }).end(bundle.outputFiles[0].text);
    return;
  }
  response.writeHead(200, { "content-type": "text/html; charset=utf-8" })
    .end('<div id="root"></div><script src="/fixture.js"></script>');
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const expected = {
  "ja-JP": {
    heading: "コンテキスト圧縮の累計使用量 · 一部のみ判明",
    rows: ["入力", "100", "出力", "10", "合計", "110", "キャッシュ読取", "40", "キャッシュ書込", "5", "記録済みリクエスト", "2"],
  },
  "zh-TW": {
    heading: "累計壓縮用量 · 部分已知",
    rows: ["輸入", "100", "輸出", "10", "總計", "110", "快取讀取", "40", "快取寫入", "5", "已記錄請求", "2"],
  },
};
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ serviceWorkers: "block" });
  await page.route("**/*", (route) => route.request().url().startsWith(`${origin}/`) ? route.continue() : route.abort());
  const actual = {};
  for (const locale of Object.keys(expected)) {
    await page.goto(`${origin}/?locale=${locale}`);
    await page.locator("[data-usage-summary] summary").click();
    const panel = page.locator("[data-compaction-usage-summary]");
    actual[locale] = {
      heading: await panel.locator(":scope > div").first().innerText(),
      rows: await panel.locator(":scope > div > span").allTextContents(),
    };
  }
  console.log(JSON.stringify(actual, null, 2));
  assert.deepEqual(actual, expected);
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}
