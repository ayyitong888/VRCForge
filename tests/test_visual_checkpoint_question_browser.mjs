import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const root = process.cwd();
const temp = await fs.mkdtemp(path.join(root, "tests", ".visual-checkpoint-question-"));
const bundle = path.join(temp, "bundle.mjs");
const front = "vrcforge://scene-capture-preview/8d886299-9be1-4baf-8e1f-e205f3a8e5fc?context=runtime%3Asession-fixture&revision=1&store=11111111111111111111111111111111";
const side = front.replace("8d886299", "9d886299");
const entry = `
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { AgentQuestionCard } from ${JSON.stringify(path.join(root, "src/components/chat/agent-question-card.tsx"))};
import { RightRuntimeSidebar } from ${JSON.stringify(path.join(root, "src/features/runtime/runtime-sidebar.tsx"))};
import { capturePreviewsForQuestion } from "./src/features/chat/questions/capture-previews";
function Fixture() {
  const [paired, setPaired] = useState(false);
  window.showPair = () => setPaired(true);
  const evidence = (resourceUri, label, clientTurnId) => ({
    originClientTurnId: "follow-up", sessionId: "session-fixture", reviewedVisualActionIds: ["same-camera"],
    reviewedCaptures: [{ resourceUri, label, clientTurnId }],
  });
  const [question, setQuestion] = useState({ ...evidence(${JSON.stringify(front)}, "front", "turn-first"), questionId: "visual-1", kind: "visual_checkpoint", status: "pending", question: "Inspect the preview", options: [
    { id: "pass", label: "Pass" }, { id: "fail", label: "Fail" }, { id: "uncertain", label: "Uncertain" }, { id: "later", label: "Later" },
  ] });
  const [answer, setAnswer] = useState(null);
  const [replyQuestionId, setReplyQuestionId] = useState("");
  const [dismissed, setDismissed] = useState(false);
  window.markCaptureUnavailable = () => setQuestion(current => ({ ...current, unavailableCaptureIds: ["missing-capture-fixture"] }));
  async function onAnswerQuestion(questionId, optionId, value) {
    if (window.failNextAnswer) {
      window.failNextAnswer = false;
      throw new Error("Network error");
    }
    setAnswer({ questionId, optionId, value });
    setQuestion((current) => ({ ...current, status: "answered" }));
  }
  return React.createElement("main", null,
    React.createElement("output", { "data-answer": true }, answer ? JSON.stringify(answer) : ""),
    React.createElement("output", { "data-reply-question": true }, replyQuestionId),
    React.createElement(AgentQuestionCard, { questions: dismissed ? [] : paired ? [question, {
      ...question, ...evidence(${JSON.stringify(side)}, "side", "turn-second"), questionId: "visual-2", status: "pending",
    }] : [question], onAnswerQuestion, onReplyInChat: setReplyQuestionId,
      onDismissQuestion: () => setDismissed(true),
      capturePreviewsForQuestion,
      resourceImageContextForQuestion: q => ({ endpoint: location.origin, chatId: "fixture", projectPath: "fixture-project", sessionId: q.sessionId, clientTurnId: q.originClientTurnId }) }),
    React.createElement(RightRuntimeSidebar, { workspaceProjectType: "general", projectWorkspace: false,
      agentProgress: [], activeDesktopActions: [], userAttachmentSources: [], authorizationStatus: { status: "ok" },
      localizeHealthMessage: () => "", pendingItems: question.status === "pending" ? [{ id: question.questionId, kind: "acceptance",
        title: question.question, chatTitle: "Checkpoint chat", onOpen: () => setDismissed(false) }] : [] }),
  );
}
createRoot(document.getElementById("root")).render(React.createElement(Fixture));
`;
await build({
  stdin: { contents: entry, resolveDir: root, sourcefile: "visual-checkpoint-entry.mjs" },
  outfile: bundle, bundle: true, format: "iife", platform: "browser",
  plugins: [{ name: "visual-checkpoint-mocks", setup(plugin) {
    plugin.onResolve({ filter: /^react-i18next$/ }, () => ({ path: "translation", namespace: "checkpoint" }));
    plugin.onLoad({ filter: /.*/, namespace: "checkpoint" }, () => ({
      contents: 'export const initReactI18next={type:"3rdParty",init(){}}; export const useTranslation=()=>({t:(key,fallback)=>({"chat.imageUnavailable":"Image unavailable","questionCard.visualCheckpoint.options.pass":"Pass","questionCard.visualCheckpoint.options.fail":"Fail","questionCard.visualCheckpoint.options.uncertain":"Uncertain","questionCard.visualCheckpoint.options.later":"Later","questionCard.visualCheckpoint.notePlaceholder":"Optional visual-checkpoint note...","questionCard.customPlaceholder":"Type another answer...","chat.send":"Send","questionCard.skip":"Skip","questionCard.skipAnswer":"Skipped","questionCard.replyInChat":"Reply in chat"}[key]||(typeof fallback==="string"?fallback:key))});',
      loader: "js",
    }));
  } }],
});
const script = await fs.readFile(bundle, "utf8");
const server = createServer((_request, response) => { response.writeHead(200, { "content-type": "text/html" }); response.end(`<div id="root"></div><script>${script}</script>`); });
server.listen(0, "127.0.0.1");
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.clock.install();
  const reads = [];
  await page.route("**/api/app/agent/resource-image", async (route) => {
    const { uri, clientTurnId } = route.request().postDataJSON();
    reads.push([uri, clientTurnId]);
    await route.fulfill({ json: {
      uri, mimeType: "image/png", sha256: "a".repeat(64),
      pngBase64: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5foAAAAASUVORK5CYII=",
    } });
  });
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator('[data-question-capture-previews] img').waitFor();
  assert.equal(await page.locator("[data-question-capture-previews]").count(), 1, "question card exposes the related capture preview");
  await page.locator("[data-question-capture-previews] button").click({ timeout: 2500 });
  const preview = page.getByRole("dialog");
  await preview.getByRole("img", { name: "front" }).waitFor();
  await page.clock.fastForward(31_000);
  assert.equal(await preview.count(), 1, "the question stays open while the user inspects an image");
  assert.equal(await page.locator("[data-answer]").textContent(), "", "previewing a capture never answers the question");
  await preview.getByRole("button", { name: "chat.closeImagePreview" }).click();
  await preview.waitFor({ state: "detached" });
  await page.evaluate(() => window.markCaptureUnavailable());
  await page.locator("[data-question-capture-unavailable]").waitFor();
  assert.equal(await page.locator("[data-question-capture-unavailable]").count(), 1, "unavailable source ids appear once beside the preview gallery");
  assert.match(await page.locator("[data-question-capture-unavailable]").innerText(), /Image unavailable.*missing-capture-fixture/);
  await page.getByRole("button", { name: "common.close", exact: true }).click();
  assert.equal(await page.getByRole("region", { name: "questionCard.label" }).count(), 0, "X hides the question card");
  assert.equal(await page.locator("[data-question-reopen='visual-1']").count(), 0, "X does not leave a collapsed card in the dock");
  assert.equal(await page.locator("[data-answer]").textContent(), "", "X never submits an answer");
  await page.locator("[data-runtime-pending-kind='acceptance']").click();
  await page.getByRole("button", { name: "Reply in chat" }).click();
  assert.equal(await page.locator("[data-reply-question]").textContent(), "visual-1", "reply-in-chat keeps the question id");
  assert.equal(await page.getByText("Recommended", { exact: true }).count(), 0, "visual checkpoints do not recommend Pass");
  const input = page.getByPlaceholder("Type another answer...");
  assert.equal(await input.count(), 1, "visual checkpoints share the compact text reply row");
  assert.equal(await input.evaluate((element) => element.tagName), "INPUT");
  assert.equal(await input.getAttribute("type"), "text");
  assert.equal(await page.locator('input[type="file"]').count(), 0);
  assert.equal(await page.getByRole("button", { name: "Send", exact: true }).isDisabled(), true);
  await input.fill("Please inspect the shoe opening; I have not decided yet.");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()), {
    questionId: "visual-1", optionId: "custom", value: "Please inspect the shoe opening; I have not decided yet.",
  }, "free text must not fabricate a pass/fail decision");
  assert.equal(await page.getByRole("region", { name: "questionCard.label" }).count(), 0);
  for (const [label, optionId] of [["Fail", "fail"], ["Uncertain", "uncertain"], ["Later", "later"], ["Skip", "skip"], ["Pass", "pass"]]) {
    await page.reload();
    if (optionId === "fail") await input.fill("Shoulder is clear; feet still need review.");
    if (optionId === "later") await page.evaluate(() => { window.failNextAnswer = true; });
    await page.getByRole("button", { name: label, exact: false }).filter({ hasText: label }).first().click();
    if (optionId === "later") {
      await page.getByText("Network error", { exact: true }).waitFor();
      assert.equal(await page.locator("[data-answer]").textContent(), "");
      await page.getByRole("button", { name: "questionCard.retry" }).click();
    }
    const answer = JSON.parse(await page.locator("[data-answer]").textContent());
    assert.equal(answer.questionId, "visual-1");
    assert.equal(answer.optionId, optionId);
    if (optionId === "fail") assert.match(answer.value, /^Fail\n\nShoulder is clear/);
    assert.equal(await page.getByRole("region", { name: "questionCard.label" }).count(), 0, `${label} closes the original question`);
    assert.equal(await page.locator("[data-question-reopen='visual-1']").count(), 0);
  }
  await page.reload();
  await page.locator("[data-question-capture-previews] img").waitFor();
  assert.deepEqual(reads.at(-1), [front, "turn-first"]);
  const start = reads.length;
  await page.evaluate(() => window.showPair());
  await page.getByRole("button", { name: "questionCard.next" }).click();
  await page.getByRole("img", { name: "side" }).waitFor();
  await page.getByRole("button", { name: "questionCard.previous" }).click();
  await page.getByRole("img", { name: "front" }).waitFor();
  await page.getByRole("button", { name: "Later" }).filter({ hasText: "Later" }).first().click();
  await page.locator("[data-question-capture-previews] button").click();
  await preview.getByRole("img", { name: "side" }).waitFor();
  assert.deepEqual(reads.slice(start), [[side, "turn-second"], [front, "turn-first"], [side, "turn-second"]],
    "two questions sharing an action fetch only their own frame, including after answering the first");
  console.log("visual checkpoint question UI: dismissal/reopen without answer, every choice closes the question, retry preserves answer, image preview passed");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
  await fs.rm(temp, { recursive: true, force: true });
}
