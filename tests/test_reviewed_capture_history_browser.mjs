import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { build } from "esbuild";

const root = process.cwd();
const evidenceDir = process.env.VRCFORGE_CAPTURE_UI_EVIDENCE_DIR ? path.resolve(process.env.VRCFORGE_CAPTURE_UI_EVIDENCE_DIR) : null;
if (evidenceDir) await mkdir(evidenceDir, { recursive: true });
const replayPath = process.env.VRCFORGE_REVIEWED_CAPTURE_REPLAY;
const rawReplay = replayPath ? JSON.parse(await readFile(replayPath, "utf8")) : null;
const fixtureSession = "parent-session";
const childSession = "child-session";
const parentChatId = rawReplay?.chat?.id || "chat-fixture";
const projectPath = rawReplay?.chat?.projectPath || "fixture-project";
const pngBase64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5foAAAAASUVORK5CYII=";
const syntheticUri = "vrcforge://scene-capture-preview/11111111-1111-4111-8111-111111111111?context=runtime%3Achild-session&revision=1&store=11111111111111111111111111111111";
const imageResponses = rawReplay?.images || {
  [syntheticUri]: { uri: syntheticUri, mimeType: "image/png", sha256: "a".repeat(64), pngBase64, sessionId: childSession, clientTurnId: "sub_task_1" },
};
const allQuestions = rawReplay?.questions || [{
  questionId: "answered-visual", originClientTurnId: "parent-turn", sessionId: fixtureSession,
  createdAt: "2026-12-22T10:00:10.000Z", answeredAt: "2026-12-22T10:00:20.000Z", status: "answered", kind: "visual_checkpoint",
  question: "Review the child capture", reviewedVisualActionIds: ["view"],
  reviewedCaptures: [{ resourceUri: syntheticUri, label: "child front", clientTurnId: "sub_task_1", sessionId: childSession }],
  unavailableCaptureIds: ["missing-capture-fixture"],
}];
const questions = allQuestions.filter(question => question.kind === "visual_checkpoint" && question.status === "answered");
let chat = rawReplay?.chat;
if (rawReplay) {
  // Keep the saved agent items and timelines intact. The raw export contains
  // archive-only placeholders for older turns, so the replay uses its full
  // current turn rows and the original question-answer rows.
  chat = { ...chat, items: chat.items.filter(item => item.type !== "agent" || item.response) };
} else {
  const event = (id, timestamp, phase) => ({ id, kind: "assistant", timestamp, payload: { phase, summary: "Parent work" } });
  const question = allQuestions[0];
  const end = "2026-12-22T10:00:30.000Z";
  chat = { id: parentChatId, sessionId: fixtureSession, projectPath, items: [
    { id: "parent-turn", type: "agent", response: { ok: true, sessionId: fixtureSession, clientTurnId: "parent-turn", turnId: "runtime-parent",
      startedAt: "2026-12-22T10:00:00.000Z", completedAt: end, plan: { summary: "Parent turn" }, observe: {},
      timeline: [event("start", "2026-12-22T10:00:00.000Z", "commentary"), event("end", end, "final_answer")] } },
    { id: "answer-1", type: "question_answer", questionId: question.questionId, originClientTurnId: question.originClientTurnId,
      askedAt: question.createdAt, updatedAt: question.answeredAt, createdAt: question.answeredAt, question: question.question,
      answer: "Pass", selectedOptionId: "pass", revision: 0 },
  ] };
}
const parentTurn = rawReplay
  ? chat.items.find(item => item.type === "agent" && questions.some(question => question.originClientTurnId === item.response?.clientTurnId))
  : chat.items[0];
assert(parentTurn, "replay includes an owner turn for an answered visual checkpoint");
if (rawReplay) {
  for (const question of questions) {
    const owner = chat.items.find(item => item.type === "agent" && item.response?.clientTurnId === question.originClientTurnId);
    assert(owner?.timeline?.length, `original owner timeline is present for ${question.questionId}`);
  }
}
const expectedQuestionIds = questions.map(question => question.questionId);
const imageReadBodies = [];
const questionReads = [];
const tasksFromRecords = [];
for (const recordPath of (process.env.VRCFORGE_SUBAGENT_CAPTURE_RECORDS || "").split("|").filter(Boolean)) {
  const record = JSON.parse(await readFile(recordPath, "utf8"));
  const response = record.result.rawResult;
  tasksFromRecords.push({ id: record.taskId, childSessionId: response.sessionId || response.session_id, parentChatId,
    projectPath, role: record.result.role, displayName: "Recorded child review", task: "Review the recorded work", status: "completed",
    createdAt: response.startedAt, startedAt: response.startedAt, stoppedAt: response.completedAt, result: record.result });
}
const hasRecordedSubagentTasks = tasksFromRecords.length > 0;
if (!tasksFromRecords.length) {
  const preview = { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "11111111-1111-4111-8111-111111111111", resourceUri: syntheticUri };
  tasksFromRecords.push({ id: "sub_task_1", childSessionId: childSession, parentChatId, projectPath, role: "llm_readonly", displayName: "Child review",
    task: "Review the child capture", status: "completed", createdAt: "2026-12-22T10:00:00.000Z", startedAt: "2026-12-22T10:00:00.000Z", stoppedAt: "2026-12-22T10:00:30.000Z",
    result: { rawResult: { ok: true, sessionId: childSession, session_id: childSession, clientTurnId: "sub_task_1", turnId: "runtime-child",
      startedAt: "2026-12-22T10:00:00.000Z", completedAt: "2026-12-22T10:00:30.000Z", plan: { summary: "Child review", reply: "Child capture" }, observe: {},
      steps: [{ kind: "tool", actionId: "view", tool: "vrc_scene_view_capture", status: "success", result: { captures: [{ angle: "front", preview }] } }],
      timeline: [
        { id: "tool-call-view", sequence: 1, timestamp: "2026-12-22T10:00:05.000Z", kind: "tool_call", payload: { actionId: "view", tool: "vrc_scene_view_capture", status: "success" } },
        { id: "tool-result-view", sequence: 2, timestamp: "2026-12-22T10:00:06.000Z", kind: "tool_result", payload: { actionId: "view", tool: "vrc_scene_view_capture", status: "success", captures: [{ angle: "front", preview }] } },
        { id: "final", sequence: 3, timestamp: "2026-12-22T10:00:30.000Z", kind: "assistant", payload: { phase: "final_answer", summary: "Child capture" } },
      ] } },
  });
}

const historyEntry = `
import React from "react"; import { createRoot } from "react-dom/client";
import i18n from "./src/i18n"; import { initReactI18next } from "react-i18next";
import messages from "./src/locales/en-US.json";
import { ConversationCard } from "./src/components/chat/conversation-card";
import { SubAgentConversation } from "./src/components/subagents/sub-agent-conversation";
import { useChatQuestionSources } from "./src/hooks/use-chat-question-sources";
import { projectConversationSteeringMessages } from "./src/lib/chat-steering-projection";
const chat = ${JSON.stringify(chat)}, questions = ${JSON.stringify(questions)}, tasks = ${JSON.stringify(tasksFromRecords)};
function Fixture() {
  const root = React.useRef(null);
  const recoveredQuestions = useChatQuestionSources(chat.items, [], location.origin, chat.sessionId || "", chat.projectPath || "");
  const projection = React.useMemo(() => projectConversationSteeringMessages(chat.items, recoveredQuestions, chat.sessionId || ""), [recoveredQuestions]);
  React.useEffect(() => { if (!root.current) root.current = createRoot(document.getElementById("root"));
    window.showHistory = () => {
      const turns = chat.items.filter(item => item.type === "agent" && projection.questionMessages.has(item.response.clientTurnId));
      root.current.render(React.createElement("main", null, ...turns.map(item => React.createElement(ConversationCard, {
        key: item.id, item, compactAgentReply: true, timelineQuestions: projection.questionMessages.get(item.response.clientTurnId),
        chatResourceImageContext: { endpoint: location.origin, chatId: chat.id, projectPath: chat.projectPath },
      }))));
    };
    window.showChildren = () => root.current.render(React.createElement(SubAgentConversation, {
      endpoint: location.origin, turns: tasks, selectedTaskId: tasks[0]?.id,
      chatResourceImageContext: { endpoint: location.origin, chatId: ${JSON.stringify(parentChatId)}, projectPath: ${JSON.stringify(projectPath)} },
    }));
    window.showHistory();
  }, [projection]);
  return React.createElement("div", { id: "root" });
}
i18n.use(initReactI18next).init({ lng: "en-US", resources: { "en-US": { translation: messages } }, interpolation: { escapeValue: false } })
  .then(() => createRoot(document.getElementById("boot")).render(React.createElement(Fixture)));
`;
const bundle = await build({ stdin: { contents: historyEntry, resolveDir: root, sourcefile: "reviewed-capture-history-entry.tsx", loader: "tsx" },
  bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic" });
const server = createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  if (url.pathname === "/") {
    response.writeHead(200, { "content-type": "text/html; charset=utf-8" });
    response.end(`<div id="boot"></div><script>${bundle.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
    return;
  }
  if (url.pathname === "/api/app/agent/questions" && request.method === "GET") {
    const questionId = url.searchParams.get("questionId") || "";
    questionReads.push({ questionId, sessionId: url.searchParams.get("sessionId"), projectRoot: url.searchParams.get("projectRoot") });
    const found = allQuestions.find(question => question.questionId === questionId);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ ok: true, count: found ? 1 : 0, questions: found ? [found] : [] }));
    return;
  }
  if (url.pathname === "/api/app/agent/resource-image" && request.method === "POST") {
    let bodyText = "";
    for await (const chunk of request) bodyText += chunk;
    const body = JSON.parse(bodyText);
    imageReadBodies.push(body);
    const saved = imageResponses[body.uri];
    if (!saved) { response.writeHead(404); response.end(); return; }
    if (rawReplay) {
      assert.equal(body.chatId, rawReplay.chat.id);
      assert.equal(body.projectPath, rawReplay.chat.projectPath);
      assert.equal(body.sessionId, saved.sessionId, "image request uses the response owner session");
      assert.equal(body.clientTurnId, saved.clientTurnId, "image request uses the response owner task or turn");
    }
    response.writeHead(200, { "content-type": "application/json" }); response.end(JSON.stringify(saved)); return;
  }
  if (url.pathname === "/api/app/agent/runs/timeline") {
    const clientTurnId = url.searchParams.get("clientTurnId") || "";
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ ok: true, run: { sessionId: url.searchParams.get("sessionId"), clientTurnId }, events: [], nextSequence: 0, hasMore: false }));
    return;
  }
  response.writeHead(404); response.end();
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  page.on("pageerror", error => console.error("PAGEERROR", error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const historyGalleries = page.locator("[data-question-history-captures]");
  await historyGalleries.first().waitFor({ timeout: 10_000 });
  const historyGalleryCount = await historyGalleries.count();
  assert.ok(historyGalleryCount >= expectedQuestionIds.length, "answered history rows keep all visual checkpoint captures");
  assert.ok(questionReads.length >= expectedQuestionIds.length, "cold history fetches each missing answered question receipt");
  if (!rawReplay) {
    assert.equal(await page.locator("[data-question-capture-unavailable]").count(), 1, "a missing reviewed capture is listed once beside its gallery");
    assert.match(await page.locator("[data-question-capture-unavailable]").innerText(), /Image unavailable.*missing-capture-fixture/);
  }
  for (let index = 0; index < await historyGalleries.count(); index += 1) {
    const gallery = historyGalleries.nth(index);
    await gallery.scrollIntoViewIfNeeded();
    await gallery.locator("img").first().waitFor({ timeout: 10_000 });
    if (rawReplay) {
      const id = await gallery.getAttribute("data-question-history-captures");
      const question = questions.find(q => q.questionId === id);
      if (question.reviewedCaptures?.length && !question.visualReview?.groups?.length) {
        const count = new Set(question.reviewedCaptures.map(frame => frame.resourceUri)).size;
        await gallery.locator("img").nth(count - 1).waitFor({ timeout: 10_000 });
        await gallery.evaluate(async element => {
          const images = [...element.querySelectorAll("img")];
          await Promise.all(images.map(image => image.decode()));
          if (images.some(image => !image.naturalWidth)) throw new Error("Incomplete review gallery");
        });
      }
    }
    await gallery.locator("button").first().click();
    await page.getByRole("dialog").waitFor();
    await page.getByRole("button", { name: "Close image preview" }).click();
  }
  assert.ok(imageReadBodies.length >= expectedQuestionIds.length, "history capture thumbnails fetched authenticated responses");
  for (const questionId of expectedQuestionIds) {
    assert.equal(await page.locator(`[data-chat-question-prompt="${questionId}"]`).count(), 1, "answered question remains a history row");
  }
  if (evidenceDir) await page.screenshot({ path: path.join(evidenceDir, "answered-history.png"), fullPage: true });
  await page.evaluate(() => window.showChildren());
  for (const task of tasksFromRecords) {
    const card = page.locator(`[data-vrcforge-agent-client-turn="${task.id}"]`);
    await card.waitFor({ timeout: 10_000 });
    if (hasRecordedSubagentTasks) {
      const activity = card.locator("button[data-activity-toggle]").first();
      if (await activity.count()) await activity.click();
      const captureGroup = card.locator("[data-agent-capture-images]").first();
      await captureGroup.waitFor({ timeout: 10_000 });
      const images = captureGroup.locator("button");
      await images.first().click();
      await card.locator("[data-agent-capture-images] img").first().waitFor({ timeout: 10_000 });
    }
  }
  for (const task of hasRecordedSubagentTasks ? tasksFromRecords : []) {
    assert.ok(imageReadBodies.some(body => body.chatId === parentChatId && body.projectPath === projectPath
      && body.sessionId === task.childSessionId && body.clientTurnId === task.id),
    "subagent image request carries the parent chat and project with child session and task id");
  }
  if (evidenceDir) {
    await page.screenshot({ path: path.join(evidenceDir, "subagent-conversations.png"), fullPage: true });
    await writeFile(path.join(evidenceDir, "reviewed-capture-ui.json"), JSON.stringify({
      replayPath, historyQuestionIds: expectedQuestionIds, historyGalleryCount,
      questionReads, subagentTaskIds: tasksFromRecords.map(task => task.id), imageRequestCount: imageReadBodies.length,
      imageRequests: imageReadBodies.map(({ uri, chatId, projectPath, sessionId, clientTurnId }) => ({ uri, chatId, projectPath, sessionId, clientTurnId })),
    }, null, 2) + "\n", "utf8");
  }
  console.log(`reviewed capture browser replay passed: ${historyGalleryCount} answered-history galleries, ${tasksFromRecords.length} subagent sessions, ${imageReadBodies.length} image requests`);
} finally {
  await browser?.close();
  await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
}
