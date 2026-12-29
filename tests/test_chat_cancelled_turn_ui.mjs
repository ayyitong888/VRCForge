import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { readFile, mkdir, writeFile } from "node:fs/promises";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const cancelled = (item) => item?.type === "agent" && (
  item.response?.status === "cancelled" || item.response?.plan?.nextStep === "cancelled"
);
// Optional read-only replay of a real transcript store. Private records stay out
// of the test fixture and are never written back or sent to a provider.
const replayStore = process.env.VRCFORGE_CANCEL_REPLAY_PATH
  ? JSON.parse(await readFile(process.env.VRCFORGE_CANCEL_REPLAY_PATH, "utf8")) : null;
const replayItems = replayStore
  ? (replayStore.chats || [replayStore]).flatMap((chat) => chat.items || []).filter(cancelled) : [];
if (replayStore) assert.ok(replayItems.length, "the original store must contain cancelled turns to replay");
const event = (id, sequence, kind, payload) => ({
  id, sequence, kind, payload, timestamp: new Date(Date.UTC(2026, 9, 23) + sequence * 1000).toISOString(),
});
const base = {
  id: "cancelled-empty", type: "agent",
  response: {
    clientTurnId: "cancelled-empty", status: "cancelled",
    plan: { reply: "Request cancelled.", summary: "Runtime turn was cancelled by the user.",
      nextStep: "cancelled", planner: "runtime", shellNeeded: false },
  },
};
const marker = event("marker", 9, "assistant", { summary: "Request cancelled.", status: "cancelled" });
const tool = [
  event("tool-call", 1, "tool_call", { actionId: "read-action", tool: "vrcforge_inspect_avatar", status: "started" }),
  event("tool-result", 2, "tool_result", { actionId: "read-action", tool: "vrcforge_inspect_avatar", status: "ok", summary: "read completed" }),
];
const commentary = event("commentary", 0, "assistant", {
  summary: "I have checked the original file.", phase: "commentary", status: "done",
});
const variant = (id, response) => ({ ...base, id, response: { ...base.response, clientTurnId: id, ...response } });
const fixtures = [
  { name: "empty", item: base },
  { name: "steps-only", item: variant("steps-only", { steps: [{
    kind: "skill", actionId: "read-action", tool: "vrcforge_inspect_avatar", status: "ok",
    result: { text: "READ_RESULT_RETAINED" },
  }] }) },
  { name: "commentary", item: variant("commentary", {
    timeline: [commentary, ...tool, marker],
    steps: [{ actionId: "read-action", result: { text: "READ_RESULT_RETAINED" } }],
  }) },
  { name: "accepted-final", item: variant("accepted-final", {
    timeline: [commentary, ...tool,
      event("accepted", 3, "assistant", { summary: "The original file is valid.", phase: "final_answer", status: "done" }), marker],
  }) },
  { name: "partial-reply", item: variant("partial-reply", {
    plan: { ...base.response.plan, publicMessages: [
      { id: "streamed-partial", phase: "final_answer", text: "I checked the first renderer before stopping." },
    ] },
  }) },
  { name: "gateway-partial-reply", item: variant("gateway-partial-reply", {
    plan: { ...base.response.plan, reply: "I checked the first renderer before stopping." },
    timeline: [event("gateway-cancelled-final", 1, "assistant", {
      summary: "I checked the first renderer before stopping.", phase: "final_answer", status: "cancelled",
    })],
  }) },
  { name: "pending-tool", item: variant("pending-tool", {
    timeline: [event("pending-call", 1, "tool_call", {
      actionId: "pending-action", tool: "vrcforge_inspect_avatar", status: "started",
    }), marker],
  }) },
  ...["cancelled", "rejected", "interrupted"].map((status) => ({
    name: `terminal-tool-${status}`, item: variant(`terminal-tool-${status}`, {
      timeline: [tool[0], event(`tool-result-${status}`, 2, "tool_result", {
        actionId: "read-action", tool: "vrcforge_inspect_avatar", status,
        summary: "The tool did not complete successfully.",
      }), marker],
    }),
  })),
  ...replayItems.map((item, index) => ({ name: `original-${index}`, item, original: true })),
];
const css = (await postcss([tailwindcss("./tailwind.config.ts")]).process(
  (await readFile("src/theme.css", "utf8")) + "\n@tailwind base; @tailwind components; @tailwind utilities;", { from: undefined },
)).css;
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { filterPersistableChats } from "./src/lib/chat-thread";
import { initializeI18n } from "./src/i18n";
import { buildChatHistory } from "./src/lib/conversation-utils";
import i18n from "./src/i18n";
const fixtures = ${JSON.stringify(fixtures)};
window.snapshots = {};
window.fixtureUnchanged = () => JSON.stringify(fixtures) === ${JSON.stringify(JSON.stringify(fixtures))};
function Fixture({ name, item }) {
  const owner = item.response.clientTurnId;
  const kept = { id: "previous", type: "user", clientTurnId: "previous", text: "Keep previous input" };
  const items = [kept,
    ...(owner ? [{ type: "user", id: "user-" + owner, text: "Withdraw input", clientTurnId: owner }] : []),
    item,
  ];
  const persisted = filterPersistableChats([{ id: name, title: "History fixture", items }]);
  window.snapshots[name] = {
    persisted: persisted[0].items.map(entry => entry.id),
    history: buildChatHistory(items, i18n.t).map(entry => entry.text),
  };
  return <ChatPresentation conversation={items} agentQuestions={[]} runtimeRuns={[]} sessionHandoffSourceChatId={name}
    editingItemId="" onAnswerQuestion={() => {}} onDismissQuestion={() => {}}>
    {({ history, attention }) => <section id={name} data-stored={attention.conversation.length}
      data-triggers={history.steeringProjection.initialUsersByTurnId.size}>
      {history.conversationItems.map(entry => <p key={entry.id} data-item={entry.id}>{entry.text || entry.type}</p>)}
    </section>}
  </ChatPresentation>;
}
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(
  <>{fixtures.map(fixture => <Fixture key={fixture.name} {...fixture} />)}</>
));
` },
  bundle: true, write: false, format: "iife", jsx: "automatic", platform: "browser",
});
const server = createServer((_req, res) => {
  res.setHeader("Content-Type", "text/html");
  res.end(`<style>${css}</style><div id="root" style="width:768px;margin:24px auto"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 1000, height: 1000 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#empty [data-item]").waitFor();
  const snapshots = await page.evaluate(() => window.snapshots);
  for (const { name } of fixtures) {
    const section = page.locator(`#${name}`);
    assert.equal(await section.innerText(), "Keep previous input", `${name}: no stopped input, tools or reply appear in history`);
    assert.equal(await section.getAttribute("data-stored"), "1", `${name}: attention data also excludes the cancelled turn`);
    assert.equal(await section.getAttribute("data-triggers"), "0", `${name}: no hidden trigger row remains`);
    assert.deepEqual(snapshots[name], { persisted: ["previous"], history: ["Keep previous input"] },
      `${name}: neither the stored conversation nor the next request contains a cancelled turn`);
  }
  assert.equal(await page.evaluate(() => window.fixtureUnchanged()), true, "rendering must not mutate original durable transcript records");
  assert.deepEqual(errors, []);
  if (process.env.VRCFORGE_CANCEL_EVIDENCE_DIR) {
    await mkdir(process.env.VRCFORGE_CANCEL_EVIDENCE_DIR, { recursive: true });
    await page.screenshot({ path: `${process.env.VRCFORGE_CANCEL_EVIDENCE_DIR}/cancelled-turns.png`, fullPage: true });
    await writeFile(`${process.env.VRCFORGE_CANCEL_EVIDENCE_DIR}/browser-validation.json`, JSON.stringify({
      fixtures: fixtures.map(({ name }) => name), originalCancelledRecords: replayItems.length,
      originalsUnchanged: true, clearedFromTranscript: true, clearedFromStorage: true, clearedFromHistory: true,
    }, null, 2));
  }
  console.log(`cancelled turn UI: ${fixtures.length} cases passed (${replayItems.length} original records replayed)`);
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
