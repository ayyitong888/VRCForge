import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const root = process.cwd();
const css = (await postcss([tailwindcss(resolve(root, "tailwind.config.ts"))]).process(
  readFileSync("src/styles.css", "utf8").replace('@import "./theme.css";', readFileSync("src/theme.css", "utf8")),
  { from: resolve(root, "src/styles.css") },
)).css;
const bundle = await build({ stdin: { resolveDir: root, loader: "tsx", contents: `
import React, { useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { initializeI18n } from "./src/i18n";
const noop = () => {};
function Fixture() {
  const [session, setSession] = useState("s");
  const [enabled, setEnabled] = useState(false);
  const [mounted, setMounted] = useState(true);
  window.setMounted = setMounted;
  const end = useRef(null);
  window.select = (on, next = "s") => { setEnabled(on); setSession(next); };
  const conversation = !mounted ? [{ id:"other", type:"user", text:"Another row" }] : ["a", "b"].map((clientTurnId, i) => ({
    id: clientTurnId, type: "agent", response: { ok: true, clientTurnId, sessionId: session,
      parentClientTurnId: i ? "a" : undefined, turnId: "turn-" + clientTurnId,
      plan: { nextStep: "done", reply: "Receipt " + clientTurnId,
        publicMessages: [{id:clientTurnId, phase:"final_answer", text:"Receipt " + clientTurnId}] } },
  }));
  return <main className="mx-auto flex h-screen max-w-3xl flex-col bg-background text-foreground">
    <ChatPresentation sessionHandoffSourceChatId={session} runtimeSessionId={session}
      resourceChatId={session} resourceImageEndpoint="http://localhost" runtimeRuns={[]} conversation={conversation} agentQuestions={[]} onAnswerQuestion={noop} editingItemId="">
      {({history}) => <ChatHistory view={history} sending={false} developerOptionsEnabled={enabled} hasQueue={false}
        conversationEndRef={end} onRevealConversationItem={noop} onConversationMouseUp={noop}
        onConversationScroll={noop} onScrollToBottom={noop} showScrollToBottom={false}
        pendingApprovalForResponse={()=>null} approvalActions={{}} backgroundGoalDeliveries={[]}
        backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
        onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
        editingText="" editingAttachments={[]} onCopyItem={noop} onRetryItem={noop} />}
    </ChatPresentation>
  </main>;
}
initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture/>));
` }, bundle: true, write: false, platform: "browser", format: "iife" });
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 900, height: 760 } });
  page.setDefaultTimeout(5000);
  await page.route("http://localhost/chat", route => route.fulfill({ contentType: "text/html",
    body: '<meta charset="utf-8"><div id="root"></div>' }));
  const queries = [];
  let delay;
  await page.route("**/api/app/diagnostics/requests", async route => {
    const query = route.request().postDataJSON();
    queries.push(query);
    if (delay) await delay;
    const id = query.clientTurnId;
    const row = { localDispatchId: id, model: "fixture", provider: "test", protocol: "messages", status: "completed",
      tools: id === "a" ? [{name:"read_file"}] : [{name:"inspect_scene"}, {name:"read_asset"}],
      ...(id === "a" ? {availability:"not_returned"} : {reasoningAvailability:"summary", latencyMs:5069,
        tokenUsage:{totalTokens:123}, output:{kind:"text_and_tool_calls",functionCallCount:2}}),
      ...(query.localDispatchId ? {items:[{kind:"summary", text:"sample-" + id}]} : {}) };
    return route.fulfill({json:{ requests:[row] }});
  });
  await page.goto("http://localhost/chat");
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const trigger = page.locator("[data-vrcforge-inspect-requests]");
  const modal = page.locator("[data-modal-shell]");
  await page.getByText("Receipt b", {exact:true}).first().waitFor();
  assert.equal(await trigger.count(), 0);
  await page.evaluate(() => window.select(true));
  await trigger.waitFor();
  assert.equal(await trigger.getAttribute("aria-label"), "Provider requests");
  assert.equal(await page.getByText("Provider requests").count(), 0);
  assert.equal(queries.length, 0);
  await trigger.click();
  await modal.getByText("No reasoning returned").waitFor();
  for (const text of ["1 tool call", "2 tool calls", "inspect_scene +1", "5069 ms", "123 Token", "Text"])
    await modal.getByText(text, {exact:true}).waitFor();
  assert.equal(await modal.locator("details").count(), 0);
  assert.deepEqual(queries.map(q => q.clientTurnId), ["a", "b"]);
  await modal.getByText("inspect_scene +1").click();
  await modal.getByText("sample-b").waitFor();
  assert.equal(await modal.getByText("sample-a").count(), 0);
  const download = page.waitForEvent("download");
  await modal.getByRole("button", {name:/Export this request/}).click();
  assert.equal((await download).suggestedFilename(), "VRCForge-request-b.json");
  assert.deepEqual(queries.map(q => [q.clientTurnId, q.localDispatchId, q.export]),
    [["a","",false], ["b","",false], ["b","b",false], ["b","b",true]]);
  await page.evaluate(() => window.setMounted(false));
  await trigger.waitFor({state:"detached"});
  assert.equal(await modal.getByText("sample-b").count(), 1);
  await page.evaluate(() => window.setMounted(true));
  await page.keyboard.press("Escape");
  await modal.waitFor({state:"detached"});
  let release;
  delay = new Promise(resolve => { release = resolve; });
  await trigger.click();
  await modal.waitFor();
  await page.evaluate(() => window.select(false));
  await modal.waitFor({state:"detached"});
  await trigger.waitFor({state:"detached"});
  release();
  await page.evaluate(() => window.select(true));
  await trigger.waitFor();
  assert.equal(await modal.count(), 0);
  await trigger.click();
  await modal.getByText("1 tool call", {exact:true}).waitFor();
  await page.evaluate(() => window.select(true, "other"));
  await modal.waitFor({state:"detached"});
  console.log("Developer toggle, merged requests, row unmount, lazy details, single export, dismissal and scope switch passed.");
} finally {
  await browser.close();
}
