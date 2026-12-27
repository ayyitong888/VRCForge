import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { createServer } from "node:http";
import { build } from "esbuild";
import { readFile, writeFile } from "node:fs/promises";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const { chromium } = createRequire(import.meta.url)(
  process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright",
);
const originalChat = process.env.VRCFORGE_TURN_REPLAY_PATH
  ? JSON.parse(await readFile(process.env.VRCFORGE_TURN_REPLAY_PATH, "utf8")) : null;
const currentReplay = process.env.VRCFORGE_CURRENT_TURN_REPLAY_PATH
  ? JSON.parse(await readFile(process.env.VRCFORGE_CURRENT_TURN_REPLAY_PATH, "utf8")) : null;
const css = (await postcss([tailwindcss("./tailwind.config.ts")]).process(
  (await readFile("src/theme.css", "utf8")) + "\n@tailwind base; @tailwind components; @tailwind utilities;", { from: undefined },
)).css;

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
import React from "react";
import { createRoot } from "react-dom/client";
import { ConversationCard, StreamingPhaseStatus } from "./src/components/chat/conversation-card";
import { conversationItemText } from "./src/lib/conversation-utils";
import { initializeI18n } from "./src/i18n";
import { projectConversationSteeringMessages } from "./src/lib/chat-steering-projection";
import { mergeConversationTimelineItems } from "./src/lib/chat-timeline-presentation";
import i18n from "./src/i18n";
window.turnActions = [];
const originalChat = ${JSON.stringify(originalChat)};
const originalProjection = projectConversationSteeringMessages(mergeConversationTimelineItems(
  (originalChat?.items || []).filter((item) => !item.composerQueued)));
const currentReplay = ${JSON.stringify(currentReplay)};
const currentProjection = projectConversationSteeringMessages(mergeConversationTimelineItems(
  (currentReplay?.items || []).filter((item) => !item.composerQueued)));

const event = (id, sequence, kind, payload) => ({
  id,
  sequence,
  timestamp: new Date(Date.UTC(2026, 8, 22) + sequence * 1000).toISOString(),
  kind,
  payload,
});
const timeline = [
  event("public-1", 0, "assistant", { summary: "public progress 1", status: "done", phase: "commentary", messageId: "message-commentary-1" }),
  event("call-1", 1, "tool_call", { actionId: "interleaved-1", tool: "vrcforge_list_directory", status: "started" }),
  event("result-1", 2, "tool_result", { actionId: "interleaved-1", tool: "vrcforge_list_directory", status: "ok", summary: "listed" }),
  event("call-extra", 2.1, "tool_call", { actionId: "interleaved-extra", tool: "vrcforge_execute_shell", status: "started" }),
  event("result-extra", 2.2, "tool_result", { actionId: "interleaved-extra", tool: "vrcforge_execute_shell", status: "ok", summary: "shell result" }),
  event("public-2", 3, "assistant", { summary: "public progress 2", status: "done", phase: "commentary", messageId: "message-commentary-2" }),
  event("call-2", 4, "tool_call", { actionId: "interleaved-2", tool: "vrcforge_find_files", status: "started" }),
  event("result-2", 5, "tool_result", { actionId: "interleaved-2", tool: "vrcforge_find_files", status: "ok", summary: "found" }),
  event("public-final", 6, "assistant", { summary: "final summary", status: "progress", phase: "final_answer", messageId: "message-final" }),
];
const item = {
  id: "interleaved-agent",
  type: "agent",
  response: {
    clientTurnId: "interleaved-browser-turn",
    plan: { reply: "final summary", summary: "final summary", nextStep: "done", planner: "fixture", shellNeeded: false },
    timeline,
    steps: [
      { actionId: "interleaved-1", result: { text: "FIRST_FULL_RESULT" } },
      { actionId: "interleaved-extra", result: { text: "EXTRA_FULL_RESULT" } },
      { actionId: "interleaved-2", result: { text: "SECOND_FULL_RESULT" } },
    ],
  },
};
const restoredItem = JSON.parse(JSON.stringify(item));
const noElapsedItem = {
  ...item,
  id: "no-elapsed-agent",
  response: {
    ...item.response,
    clientTurnId: "no-elapsed-turn",
    timeline: [event("no-elapsed-call", 0, "tool_call", { actionId: "no-elapsed-action", tool: "vrcforge_list_directory", status: "ok" })],
  },
};
const streamingItem = {
  id: "interleaved-streaming",
  type: "streaming",
  clientTurnId: "interleaved-streaming-turn",
  createdAt: "2026-09-22T00:00:00.000Z",
  text: "final summary",
  timeline,
};
const activeStreamingItem = {
  id: "active-streaming",
  type: "streaming",
  clientTurnId: "active-streaming-turn",
  createdAt: "2026-09-22T00:00:00.000Z",
  phase: "running_tool",
  text: "The model's original progress text stays visible.",
  timeline: [event("active-call", 1, "tool_call", { actionId: "active-action", tool: "vrcforge_list_directory", status: "started" })],
};
const resumedStreamingItem = {
  ...activeStreamingItem,
  id: "resumed-streaming",
  clientTurnId: "resumed-streaming-turn",
  timeline: [...activeStreamingItem.timeline, event("active-result", 2, "tool_result", {
    actionId: "active-action", callEventId: "active-call", tool: "vrcforge_list_directory", status: "ok",
  })],
  phase: "waiting_for_model",
};
const failedItem = {
  ...item,
  id: "interleaved-failed",
  response: {
    ...item.response,
    plan: { ...item.response.plan, plannerFailure: { code: "provider_timeout" } },
  },
};
const commentaryOnlyItem = {
  id: "interleaved-commentary-only",
  type: "agent",
  response: {
    clientTurnId: "interleaved-commentary-only-turn",
    plan: { reply: "", summary: "The turn ended without a final answer.", reason: "native_final_answer_missing", nextStep: "needs_user_action", planner: "fixture", shellNeeded: false },
    timeline: [
      event("commentary-only", 0, "assistant", { summary: "same public commentary", status: "done", phase: "commentary", messageId: "message-commentary-only" }),
    ],
  },
};
const abnormalEndingItem = {
  ...commentaryOnlyItem,
  id: "abnormal-ending",
  response: {
    ...commentaryOnlyItem.response,
    clientTurnId: "abnormal-ending-turn",
    turnStatus: { status: "failed" },
    plan: {
      ...commentaryOnlyItem.response.plan,
      nextStep: "planner_failed",
      businessStatus: { code: "native_final_answer_missing", message: "Provider fallback text." },
    },
  },
};
const steeringUser = {
  id: "user-interleaved-steering",
  type: "user",
  text: "Please check the menu too.",
  clientTurnId: "interleaved-steering-client-turn",
  createdAt: new Date(Date.UTC(2026, 8, 22) + 2500).toISOString(),
};
const userTrigger = {
  id: "user-interleaved-browser-turn",
  type: "user",
  text: "Inspect the outfit.",
  clientTurnId: "interleaved-browser-turn",
  createdAt: new Date(Date.UTC(2026, 8, 22)).toISOString(),
};
const steeringProjection = projectConversationSteeringMessages([userTrigger, steeringUser, item]);
const steeringAgent = steeringProjection.items.find((candidate) => candidate.type === "agent");
const interleavedSteeringMessages = steeringProjection.messagesByTurn.get(steeringAgent) || [];
function InitialUser() {
  const [editing, setEditing] = React.useState(false);
  const [text, setText] = React.useState(userTrigger.text);
  return <div data-turn-initial-user><ConversationCard item={{...userTrigger,
    attachments:[{id:"turn-attachment",name:"original.txt",type:"text/plain",size:4,text:"note"}]}}
    canRetry canEdit editing={editing} editingText={text} onEditTextChange={setText}
    onCopyItem={(entry) => window.turnActions.push(["copy", entry.id])}
    onRetryItem={(id) => window.turnActions.push(["retry", id])}
    onEditItem={(id) => {window.turnActions.push(["edit", id]);setEditing(true);}}
    onEditItemSave={() => {window.turnActions.push(["save",text]);setEditing(false);}}
    onEditItemCancel={() => setEditing(false)} /></div>;
}
window.turnLabels = () => ({copy:i18n.t("chat.copyMessage"),retry:i18n.t("chat.retryMessage"),edit:i18n.t("chat.editMessage"),save:i18n.t("chat.saveEdit")});
window.abnormalEndingLabels = () => [
  i18n.t("chat.runtimeTerminal.turnFailedStatus"), i18n.t("chat.runtimeTerminal.missingFinalAnswerNotice"),
];
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(
  <>
    <section id="live"><ConversationCard item={item}
      onCopyItem={async entry => { window.copied = conversationItemText(entry, i18n.t); return true; }}
      initialUserContent={<div data-turn-initial-user><ConversationCard item={userTrigger} /></div>} /></section>
    <section id="restored"><ConversationCard item={restoredItem}
      initialUserContent={<div data-turn-initial-user><ConversationCard item={JSON.parse(JSON.stringify(userTrigger))} /></div>} /></section>
    <section id="streaming"><ConversationCard item={streamingItem}
      initialUserContent={<div data-turn-initial-user><ConversationCard item={userTrigger} /></div>} /></section>
    <section id="no-elapsed"><ConversationCard item={noElapsedItem}
      initialUserContent={<div data-turn-initial-user><ConversationCard item={userTrigger} /></div>} /></section>
    <section id="active-streaming"><ConversationCard item={activeStreamingItem}
      initialUserContent={<div data-turn-initial-user><ConversationCard item={userTrigger} /></div>} />
      <StreamingPhaseStatus item={activeStreamingItem} nowMs={Date.now()} /></section>
    <section id="resumed-streaming"><ConversationCard item={resumedStreamingItem} />
      <StreamingPhaseStatus item={resumedStreamingItem} nowMs={Date.now()} /></section>
    <section id="failed"><ConversationCard item={failedItem} /></section>
    <section id="commentary-only"><ConversationCard item={commentaryOnlyItem} /></section>
    <section id="abnormal-ending"><ConversationCard item={JSON.parse(JSON.stringify(abnormalEndingItem))} /></section>
    <section id="steering-expanded" data-top-level-user-count={steeringProjection.items.filter((entry) => entry.type === "user").length}>
      <ConversationCard item={steeringAgent} interleavedUserMessages={interleavedSteeringMessages}
        initialUserContent={<InitialUser />} />
    </section>
    <section id="original-replay">{originalProjection.items.map((entry) => {
      const turnId = entry.type === "agent" ? entry.response.clientTurnId : entry.clientTurnId;
      const initial = originalProjection.initialUsersByTurnId.get(turnId);
      return <div key={entry.id} data-original-turn><ConversationCard item={entry}
        interleavedUserMessages={originalProjection.messagesByTurn.get(entry)}
        initialUserContent={initial ? <div data-turn-initial-user><ConversationCard item={initial} /></div> : undefined} /></div>;
    })}</section>
    <section id="current-replay">{currentProjection.items.map((entry) => {
      const turnId = entry.type === "agent" ? entry.response.clientTurnId : entry.clientTurnId;
      const initial = currentProjection.initialUsersByTurnId.get(turnId);
      return <div key={entry.id} data-current-replay-turn={turnId || entry.id}><ConversationCard item={entry}
        interleavedUserMessages={currentProjection.messagesByTurn.get(entry)}
        initialUserContent={initial ? <div data-turn-initial-user><ConversationCard item={initial} /></div> : undefined} /></div>;
    })}</section>
  </>,
));
`,
  },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
});

const server = createServer((_req, res) => {
  res.setHeader("Content-Type", "text/html");
  res.end(`<style>${css}</style><div id="root" style="width:768px;margin:24px auto"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});

let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({
    headless: true,
    channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge",
  });
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#live [data-vrcforge-agent-client-turn]").waitFor();

  const activityToggle = (turn) => turn.locator("button[data-activity-toggle]:has([data-chat-turn-elapsed])");
  if (currentReplay) {
    const current = page.locator("#current-replay");
    const sourceUsers = currentReplay.items.filter((entry) => entry.type === "user");
    const sourceTurns = currentReplay.items.filter((entry) => entry.type === "agent" || entry.type === "streaming");
    assert.ok(sourceUsers.length > 0 && sourceTurns.length > 0, "current replay includes real user triggers and runtime turns");
    assert.equal(await current.locator("[data-turn-initial-user]").count(), sourceUsers.length, "each actual initial user renders once");
    const receipts = [];
    for (const item of sourceTurns) {
      const turnId = item.type === "agent" ? item.response.clientTurnId : item.clientTurnId;
      const turn = current.locator("[data-current-replay-turn]").filter({ has: page.locator(item.type === "agent"
        ? `[data-vrcforge-agent-client-turn="${turnId}"]`
        : `[data-conversation-streaming-turn="${turnId}"]`) });
      const header = turn.locator("[data-chat-turn-elapsed]").first();
      assert.equal(await header.count(), 1, "real runtime turn retains one process header");
      const initial = turn.locator("[data-turn-initial-user] [data-user-message-bubble]");
      const checkOrder = async () => {
        const userBox = await initial.boundingBox();
        const headerBox = await header.boundingBox();
        assert.ok(userBox && headerBox && userBox.y + userBox.height <= headerBox.y, "actual user precedes the process header");
      };
      await checkOrder();
      const title = (await header.locator("[data-agent-turn-process-title]").innerText()).trim();
      assert.doesNotMatch(await header.innerText(), /Called \d+ tools/, "real process header omits the tool total");
      const events = item.type === "agent" ? item.response.timeline || [] : item.timeline || [];
      const pendingActions = new Map();
      let invocations = 0;
      const uniqueEvents = [...new Map(events.map((entry) => [entry.id, entry])).values()]
        .sort((left, right) => Date.parse(left.timestamp) - Date.parse(right.timestamp) || left.sequence - right.sequence || left.id.localeCompare(right.id));
      for (const entry of uniqueEvents) {
        const action = entry.payload?.actionId || entry.id;
        if (entry.kind === "tool_call") {
          invocations += 1;
          pendingActions.set(action, (pendingActions.get(action) || 0) + 1);
        } else if (entry.kind === "tool_result") {
          const pending = pendingActions.get(action) || 0;
          if (pending) pendingActions.set(action, pending - 1);
          else invocations += 1;
        }
      }
      receipts.push({ turnId, invocations, title, initialUserBeforeProcessHeader: true });
    }
    if (process.env.VRCFORGE_TURN_EVIDENCE_DIR) {
      await current.screenshot({ path: process.env.VRCFORGE_TURN_EVIDENCE_DIR + "/current-collapsed.png" });
    }
    for (const turn of await current.locator("[data-current-replay-turn]").all()) {
      const header = turn.locator("[data-chat-turn-elapsed]").first();
      if (!await header.count()) continue;
      const userBox = await turn.locator("[data-turn-initial-user] [data-user-message-bubble]").boundingBox();
      const headerBox = await header.boundingBox();
      assert.ok(userBox.y + userBox.height <= headerBox.y, "current replay preserves user-first order");
      const toggle = activityToggle(turn);
      if (await toggle.count() && await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
      const firstTools = turn.locator("[data-agent-tool-call-group]").first();
      await firstTools.locator("button").first().click();
      const firstInvocation = firstTools.locator("button.group\\/run").first();
      assert.equal(await firstInvocation.count(), 1, "real grouped tools remain individually inspectable");
      await firstInvocation.click();
      const outputCard = firstTools.locator("[data-agent-invocation-output-card]");
      assert.equal(await outputCard.count(), 1, "real tool expansion retains its original result card");
      assert.ok((await outputCard.locator("pre").innerText()).trim(), "real tool result content is not lost behind tool groups");
      await firstInvocation.click();
      await firstTools.locator("button").first().click();
    }
    if (process.env.VRCFORGE_TURN_EVIDENCE_DIR) {
      await current.screenshot({ path: process.env.VRCFORGE_TURN_EVIDENCE_DIR + "/current-expanded.png" });
      await writeFile(process.env.VRCFORGE_TURN_EVIDENCE_DIR + "/current-browser-validation.json", JSON.stringify({ replayId: currentReplay.id, receipts, errors }, null, 2));
    }
    assert.deepEqual(errors, [], "actual current runtime data renders without browser errors");
    console.log("current runtime replay: initial user order, compact process titles, collapsed and expanded passed");
  } else {
  const live = page.locator("#live");
  const restored = page.locator("#restored");
  const streaming = page.locator("#streaming");
  const activeStreaming = page.locator("#active-streaming");
  const resumedStreaming = page.locator("#resumed-streaming");
  assert.equal(await live.locator("[data-chat-turn-elapsed]").count(), 1, "completed turn keeps one elapsed header");
  assert.equal(await restored.locator("[data-chat-turn-elapsed]").count(), 1, "serialized timeline keeps one elapsed header");
  const liveText = await live.innerText();
  const restoredText = await restored.innerText();
  assert.deepEqual(restoredText, liveText, "serialized durable projection restores the same visible order");
  assert.equal((liveText.match(/final summary/g) || []).length, 1, "completed summary remains visible");
  assert.equal((liveText.match(/public progress 1/g) || []).length, 1, "commentary 1 renders inline chronologically");
  assert.equal((liveText.match(/public progress 2/g) || []).length, 1, "commentary 2 renders inline chronologically");
  assert.equal((liveText.match(/vrcforge_(list_directory|find_files)/g) || []).length, 0, "collapsed tool groups hide individual tool identifiers");
  const streamingText = await streaming.innerText();
  assert.equal(await streaming.locator("[data-chat-turn-elapsed]").count(), 1, "streaming turn has one elapsed header");
  assert.equal((streamingText.match(/public progress 1/g) || []).length, 1, "streaming keeps the first public update");
  assert.equal((streamingText.match(/public progress 2/g) || []).length, 1, "streaming keeps the second public update");
  assert.equal((streamingText.match(/final summary/g) || []).length, 1, "streaming suppresses only the duplicate trailing assistant text");
  assert.equal(await page.locator("#failed [data-vrcforge-terminal-status]").count(), 1, "terminal failure styling belongs only to the final assistant row");
  const commentaryOnly = page.locator("#commentary-only");
  assert.equal(await commentaryOnly.locator("[data-chat-turn-elapsed]").count(), 1, "commentary-only turns retain an elapsed header");
  assert.equal((await commentaryOnly.innerText()).includes("The turn ended without a final answer."), false, "commentary-only plan summary is not promoted to a final answer");
  assert.equal(await commentaryOnly.locator("[data-vrcforge-missing-final-answer]").count(), 1, "commentary-only turns show the local missing-final status");
  assert.ok((await commentaryOnly.locator("[data-vrcforge-missing-final-answer]").innerText()).trim(), "missing-final status is visible without fabricating a model answer");
  const abnormalEnding = page.locator("#abnormal-ending");
  const standaloneNotice = abnormalEnding.locator("[data-vrcforge-terminal-status='native_final_answer_missing']");
  assert.equal(await standaloneNotice.count(), 1, "the failed receipt renders one dedicated terminal notice");
  for (const label of await page.evaluate(() => window.abnormalEndingLabels())) {
    assert.ok((await standaloneNotice.innerText()).includes(label), "the terminal notice uses the localized failure label and explanation");
  }
  assert.doesNotMatch(await abnormalEnding.innerText(), /Provider fallback text\.|The turn ended without a final answer\./);
  assert.equal(await abnormalEnding.locator("[data-chat-user-action-awaiting-receipt]").count(), 0, "a silent stop is not waiting for the user");
  const steeringExpanded = page.locator("#steering-expanded");
  assert.equal(await steeringExpanded.getAttribute("data-top-level-user-count"), "0", "the initial user belongs to its owning turn");
  assert.equal(await steeringExpanded.locator("[data-turn-initial-user]").count(), 1, "initial user remains visible once");
  assert.equal(await steeringExpanded.locator("[data-chat-steering-message]").count(), 1, "flat feed shows mid-turn steering inline in chronological order");
  const assertTurnLayout = async (turn) => {
    const header = await turn.locator("[data-chat-turn-elapsed]").first().boundingBox();
    const initial = await turn.locator("[data-turn-initial-user] [data-user-message-bubble]").boundingBox();
    const steers = await turn.locator("[data-chat-steering-message] [data-user-message-bubble]").all();
    assert.ok(initial && header, "initial user and elapsed header have visible bounds");
    assert.ok(initial.y + initial.height <= header.y, "initial user precedes its own elapsed header");
    for (const steer of steers) {
      const rect = await steer.boundingBox();
      assert.ok(Math.abs(rect.x + rect.width - initial.x - initial.width) < 1, "initial and steering bubbles share the right edge");
      assert.ok(rect.y > initial.y, "steering follows initial user");
    }
  };
  for (const turn of [live, restored, streaming]) {
    await assertTurnLayout(turn);
  }
  const noElapsed = page.locator("#no-elapsed");
  await assertTurnLayout(noElapsed);
  const noElapsedHeader = noElapsed.locator("[data-chat-turn-elapsed]").first();
  const processTitle = noElapsed.locator("[data-agent-turn-process-title]").first();
  assert.equal(await noElapsedHeader.count(), 1, "elapsed header exists when duration is unavailable");
  assert.equal(await processTitle.count(), 1, "process has one semantic primary title when elapsed time is unavailable");
  assert.ok((await processTitle.innerText()).trim(), "the semantic process title is not empty");
  assert.doesNotMatch(await processTitle.innerText(), /1|工具|tools?\b|calls?\b/i, "tool count is not the primary process title");
  assert.doesNotMatch(await noElapsedHeader.innerText(), /Called \d+ tools/, "process header omits the tool count even when duration is unavailable");
  await assertTurnLayout(steeringExpanded);
  const steeringKinds = () => steeringExpanded.locator("[data-vrcforge-turn-timeline] > *").evaluateAll((rows) => rows.flatMap((row) => {
    if (row.hasAttribute("data-chat-turn-elapsed") || row.querySelector("[data-chat-turn-elapsed]") || row.hasAttribute("data-vrcforge-final-reply") || row.hasAttribute("data-agent-turn-provider")) return [];
    return [row.hasAttribute("data-chat-steering-message")
      ? "steer"
      : row.querySelector("[data-testid='chat-markdown-agent']")
      ? "progress"
      : row.hasAttribute("data-agent-tool-call-group")
        ? "tool"
        : "other"];
  }));
  const foldedKinds = ["progress", "steer", "progress"];
  assert.deepEqual(await steeringKinds(), foldedKinds, "folding hides only tool activity, preserving all dialogue in order");
  await activityToggle(steeringExpanded).click();
  assert.deepEqual(await steeringKinds(), ["progress", "tool", "steer", "progress", "tool"], "tools reappear in timestamp order around steering");
  await activityToggle(steeringExpanded).click();
  assert.deepEqual(await steeringKinds(), foldedKinds, "folding again leaves the same dialogue visible");
  assert.equal(await steeringExpanded.locator("[data-vrcforge-final-reply]").count(), 1);
  const initialUser = steeringExpanded.locator("[data-turn-initial-user]");
  const labels = await page.evaluate(() => window.turnLabels());
  assert.ok((await initialUser.innerText()).includes("original.txt"), "initial attachment survives turn projection");
  await initialUser.getByRole("button",{name:labels.copy,exact:true}).click();
  await initialUser.getByRole("button",{name:labels.retry,exact:true}).click();
  await initialUser.getByRole("button",{name:labels.edit,exact:true}).click();
  await initialUser.locator("textarea").fill("Updated initial user");
  await initialUser.getByRole("button",{name:labels.save,exact:true}).click();
  assert.deepEqual(await page.evaluate(() => window.turnActions),[
    ["copy","user-interleaved-browser-turn"],["retry","user-interleaved-browser-turn"],
    ["edit","user-interleaved-browser-turn"],["save","Updated initial user"],
  ], "initial message copy/retry/edit/save keep their original item identity");
  assert.equal(await activeStreaming.locator("[data-turn-initial-user]").count(),1,"streaming initial user survives when no process fold exists");
  if (originalChat) {
    const original = page.locator("#original-replay");
    assert.equal(await original.locator("[data-turn-initial-user]").count(), 2, "both original turn triggers render once");
    assert.equal(await original.locator("[data-chat-steering-message]").count(), 1, "original consumed steer renders once; cancelled queue is excluded");
    const originalTurn = original.locator("[data-original-turn]").first();
    await assertTurnLayout(originalTurn);
    const originalText = await original.innerText();
    for (const item of originalChat.items.filter((entry) => entry.type === "agent")) {
      assert.ok(originalText.includes(item.response.plan.reply.slice(-60).replaceAll("`", "")), "original final answer remains visible");
    }
    if (process.env.VRCFORGE_TURN_EVIDENCE_DIR) {
      await original.screenshot({path: process.env.VRCFORGE_TURN_EVIDENCE_DIR + "/original-expanded.png"});
      await writeFile(process.env.VRCFORGE_TURN_EVIDENCE_DIR + "/browser-validation.json", JSON.stringify({originalChatId:originalChat.id, initialUsers:2, steeringUsers:1, initialUserBeforeProcessHeader:true,rightEdgeEqual:true,finalAnswersVisible:true},null,2));
    }
  }
  assert.equal((await commentaryOnly.innerText()).match(/same public commentary/g)?.length, 1, "commentary-only text renders directly in the feed");

  for (const turn of [live, restored]) {
    const toggle = activityToggle(turn);
    assert.equal(await toggle.getAttribute("aria-expanded"), "false");
    assert.equal(await turn.locator("[data-agent-tool-call-group]").count(), 0);
    await toggle.click();
    assert.equal(await toggle.getAttribute("aria-expanded"), "true");
  }
  const expandedText = await live.innerText();
  const expandedKinds = await live.locator("[data-vrcforge-turn-timeline] > *").evaluateAll((rows) => rows.flatMap((row) => {
    if (row.hasAttribute("data-chat-turn-elapsed") || row.querySelector("[data-chat-turn-elapsed]") || row.hasAttribute("data-vrcforge-final-reply") || row.hasAttribute("data-agent-turn-provider")) return [];
    return [row.querySelector("[data-testid='chat-markdown-agent']")
      ? "progress"
      : row.hasAttribute("data-agent-tool-call-group")
        ? "tool"
        : "other"];
  }));
  assert.deepEqual(expandedKinds, ["progress", "tool", "progress", "tool"], "feed order is progress, tool, progress, tool");
  assert.equal(await live.locator("[data-vrcforge-final-reply]").innerText(), "final summary");
  assert.ok(expandedText.indexOf("final summary") > expandedText.indexOf("public progress 2"),
    "the final summary follows the public progress rows");

  const restoredExpandedText = await restored.innerText();
  assert.ok(restoredExpandedText.includes("public progress 1") && restoredExpandedText.includes("public progress 2"), "serialized timeline renders progress rows directly");

  const toolGroups = live.locator("[data-agent-tool-call-group]");
  assert.equal(await toolGroups.count(), 2, "assistant prose splits consecutive tool groups");
  assert.equal(await toolGroups.nth(0).locator("button").first().getAttribute("aria-expanded"), "false", "consecutive tools start collapsed");
  assert.equal(await toolGroups.nth(0).locator("button.group\\/run").count(), 0, "collapsed group hides individual calls");
  assert.equal(await streaming.locator("[data-agent-tool-call-group]").count(), 2, "streaming uses the same groups");
  assert.equal(await streaming.locator("[data-agent-tool-call-group] button").first().getAttribute("aria-expanded"), "false", "streaming does not force tool group open");
  const activeStatus = activeStreaming.locator("[data-chat-current-activity]");
  assert.equal(await activeStatus.count(), 1, "one current status is shown for the active turn");
  assert.equal(await activeStreaming.locator("[data-conversation-streaming-turn] + [data-chat-current-activity]").count(), 1, "the current status sits after timeline and model text");
  assert.match(await activeStatus.innerText(), /Listed a directory/, "running tool status comes from the live tool event");
  assert.match(await activeStreaming.innerText(), /The model's original progress text stays visible\./, "the status does not replace model progress text");
  assert.equal(await resumedStreaming.locator("[data-chat-current-activity]").getAttribute("data-vrcforge-streaming-phase"), "waiting_for_model", "the current status follows the latest runtime phase");
  assert.doesNotMatch(await resumedStreaming.locator("[data-chat-current-activity]").innerText(), /Listed a directory|vrcforge_list_directory/, "a completed prior tool does not remain as the current status");
  assert.equal(await live.locator("[data-chat-current-activity]").count(), 0, "completed turns collapse the live status");
  await page.emulateMedia({ reducedMotion: "reduce" });
  assert.equal(await activeStatus.locator(".chat-current-activity__label").evaluate((element) => getComputedStyle(element).animationName), "none", "reduced motion disables the shimmer");
  await toolGroups.nth(0).locator("button").first().click();
  const calls = toolGroups.nth(0).locator("button.group\\/run");
  assert.equal(await calls.count(), 2, "mixed tool kinds share one consecutive group");
  const firstInvocation = calls.first();
  await firstInvocation.click();
  await live.getByText("FIRST_FULL_RESULT", { exact: false }).waitFor();
  assert.equal(await live.locator("[data-agent-invocation-output-card]").count(), 1, "expanded tool result is rendered once");
  await calls.nth(1).click();
  await live.getByText("EXTRA_FULL_RESULT", { exact: false }).waitFor();
  assert.equal(await live.locator("[data-agent-invocation-output-card]").count(), 2, "all grouped results remain inspectable");
  const copy = live.getByRole("button", { name: labels.copy, exact: true });
  assert.equal(await copy.count(), 1, "one copy action for the agent even with two tools open");
  await copy.click();
  assert.equal(await page.evaluate(() => window.copied), "public progress 1\n\npublic progress 2\n\nfinal summary");
  assert.deepEqual(errors, []);
  console.log("interleaved timeline browser: order, expansion, and serialized restore passed");
  }
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
