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
import { mockIPC } from "@tauri-apps/api/mocks";
import { emit } from "@tauri-apps/api/event";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { initializeI18n } from "./src/i18n";
mockIPC(() => {}, { shouldMockEvents: true });
window.progress = payload => emit("vrcforge-backend-event", { type: "packageProgress", payload });
const noop = () => {};
function Fixture() {
  const [session, setSession] = useState("session-a");
  const [turns, setTurns] = useState(["turn-1"]);
  const [settled, setSettled] = useState(false);
  const end = useRef(null);
  window.select = (session, turns, settled = false) => {
    setSession(session); setTurns(turns); setSettled(settled);
  };
  const conversation = turns.flatMap(clientTurnId => [
    { id: "user-" + clientTurnId, type: "user", text: "Install the project dependencies.", clientTurnId },
    settled ? { id: "response-" + clientTurnId, type: "agent", response: { ok: true, clientTurnId,
      sessionId: session, plan: { nextStep: "done", reply: "Install receipt received.",
        publicMessages: [{id:"receipt", phase:"final_answer", text:"Install receipt received."}] } } } :
      { id: "stream-" + clientTurnId, type: "streaming", clientTurnId, text: "", phase: "executing",
        timeline: [{ id: "call", kind: "tool_call", sequence: 0, payload: {
          tool: "vrcforge_install_vpm_package", status: "started", actionId: "install-call" } }] }
  ]);
  return <main className="mx-auto flex h-screen max-w-3xl flex-col bg-background text-foreground">
    <ChatPresentation sessionHandoffSourceChatId={session} runtimeSessionId={session}
      runtimeRuns={[]} conversation={conversation} agentQuestions={[]} onAnswerQuestion={noop} editingItemId="">
      {({history}) => <ChatHistory view={history} sending={!settled} hasQueue={false}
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
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 900, height: 500 } });
  page.setDefaultTimeout(5000);
  await page.route("http://localhost/chat", route => route.fulfill({ contentType: "text/html",
    body: '<meta charset="utf-8"><div id="root"></div>' }));
  await page.goto("http://localhost/chat");
  await page.addStyleTag({ content: css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const bars = page.locator("[data-chat-package-progress]");
  const base = { scope: "agent", sessionId: "session-a", clientTurnId: "turn-1", requestId: "op-a",
    phase: "downloading", packages: ["com.vrchat.avatars@3.8.2"], completed: 1, total: 3, downloadedBytes: 153600 };
  async function send(change = {}) {
    await page.evaluate(async data => {
      await window.progress(data);
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }, { ...base, ...change });
  }
  async function select(session, turns, settled = false) {
    await page.evaluate(args => window.select(...args), [session, turns, settled]);
    await page.locator(`[data-vrcforge-turn-state="${settled ? "settled" : "streaming"}"]`).first().waitFor();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  await page.locator('[data-conversation-streaming-turn="turn-1"]').waitFor();
  await send({ scope: "create" });
  await send({ sessionId: "other" });
  await send({ clientTurnId: "other" });
  await send({ sessionId: undefined });
  assert.equal(await bars.count(), 0);
  await send();
  await bars.first().waitFor();
  assert.match(await bars.first().innerText(), /com\.vrchat\.avatars@3\.8\.2/);
  assert.match(await bars.first().innerText(), /153\.6\s+kB/);
  assert.equal(await bars.locator("progress").getAttribute("value"), "1");
  assert.equal(await bars.locator("progress").getAttribute("max"), "3");
  if (process.env.VRCFORGE_TEST_SCREENSHOTS) {
    await page.screenshot({ path: join(process.env.VRCFORGE_TEST_SCREENSHOTS, "agent-vpm-download.png") });
  }
  await send({ requestId: "op-b", clientTurnId: undefined, packages: [], completed: undefined, total: undefined,
    downloadedBytes: undefined, phase: "resolving" });
  assert.equal(await bars.count(), 2);
  assert.equal(await page.locator('[data-chat-package-progress="op-b"] progress').getAttribute("value"), null);
  await send({ phase: "failed" });
  await send({ phase: "extracting" });
  assert.equal(await bars.count(), 1);
  await send({ requestId: "op-b", phase: "done" });
  assert.equal(await bars.count(), 0);

  await select("session-a", ["turn-1", "turn-2"]);
  await send({ requestId: "ambiguous", clientTurnId: undefined });
  assert.equal(await bars.count(), 0);
  await send({ requestId: "op-2", clientTurnId: "turn-2" });
  assert.equal(await page.locator('[data-conversation-item-id="stream-turn-2"] [data-chat-package-progress]').count(), 1);
  await select("session-b", ["turn-2"]);
  assert.equal(await bars.count(), 0);
  await send({ requestId: "op-2", clientTurnId: "turn-2" });
  assert.equal(await bars.count(), 0);
  await send({ sessionId: "session-b", clientTurnId: "turn-2", requestId: "b-owned" });
  assert.equal(await bars.count(), 1);
  await select("session-b", ["turn-2"], true);
  await send({ sessionId: "session-b", clientTurnId: "turn-2", requestId: "b-owned" });
  assert.equal(await bars.count(), 0);
  assert.match(await page.locator("main").innerText(), /Install receipt received/);
  if (process.env.VRCFORGE_TEST_SCREENSHOTS) {
    await page.screenshot({ path: join(process.env.VRCFORGE_TEST_SCREENSHOTS, "agent-vpm-settled.png") });
  }
  console.log("Chat VPM progress ownership, concurrent operations, missing counts, switching and settlement passed.");
} finally {
  await browser.close();
}
