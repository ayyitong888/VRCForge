import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const root = process.cwd();
const replay = process.env.VRCFORGE_OBSERVATION_REPLAY
  ? JSON.parse(await fs.readFile(process.env.VRCFORGE_OBSERVATION_REPLAY, "utf8")) : null;
const temp = await fs.mkdtemp(path.join(root, "tests", ".visual-checkpoint-question-"));
const bundle = path.join(temp, "bundle.mjs");
const front = "vrcforge://scene-capture-preview/8d886299-9be1-4baf-8e1f-e205f3a8e5fc?context=runtime%3Asession-fixture&revision=1&store=11111111111111111111111111111111";
const side = front.replace("8d886299", "9d886299");
const observation = `vrcforge://runtime-observation/${"a".repeat(32)}/frames/4?context=runtime%3Asession-fixture&projectStore=${"b".repeat(32)}&revision=1&store=${"c".repeat(32)}`;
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
    reviewedCaptures: [{ resourceUri, label, clientTurnId }, ...(resourceUri === ${JSON.stringify(front)}
      ? [{ resourceUri: ${JSON.stringify(side)}, label: "extra view", clientTurnId: "turn-extra" }] : [])],
    visualReview: { notice: "The lower area still needs a closer photo.", followup: "Please review the lower area and attach a closer photo.", groups: resourceUri === ${JSON.stringify(front)} ? [
      { label: "Side view", captures: [{ resourceUri: ${JSON.stringify(side)}, label: "side", clientTurnId: "turn-extra", sessionId: "session-fixture" }] },
      { label: "Front view", details: ["Compare the current front view."], captures: [
        { resourceUri, label, clientTurnId, sessionId: "session-fixture" },
        { resourceUri: ${JSON.stringify(observation)}, label: "detail", clientTurnId, sessionId: "session-fixture" },
      ] },
      { label: "Top view", captures: [] },
    ] : [
      { label: "Side view", captures: [{ resourceUri, label, clientTurnId, sessionId: "session-fixture" }] },
      { label: "Detail view", captures: [{ resourceUri: ${JSON.stringify(observation)}, label: "detail", clientTurnId, sessionId: "session-fixture" }] },
    ] },
  });
  const [question, setQuestion] = useState({ ...evidence(${JSON.stringify(front)}, "front", "turn-first"), questionId: "visual-1", kind: "visual_checkpoint", status: "pending", question: "The lower area still needs a closer photo.\\n\\nDoes the outfit look right?", userActionSummary: {
    completedWork: "Completed", userAction: "Please operate this", afterUserAction: "Then the agent will continue",
  }, options: [
    { id: "approve-outfit", label: "Approve outfit", resolution: "pass" },
    { id: "request-adjustment", label: "Request adjustment", value: "tool-listed-adjustment", resolution: "fail" },
    { id: "uncertain-option", label: "Uncertain", resolution: "uncertain" }, { id: "later-option", label: "Later", resolution: "later" },
  ] });
  const [answer, setAnswer] = useState(null);
  const [replyQuestionId, setReplyQuestionId] = useState("");
  const [dismissed, setDismissed] = useState(false);
  window.markCaptureUnavailable = () => setQuestion(current => ({ ...current, unavailableCaptureIds: ["missing-capture-fixture"] }));
  window.requireDisplay = () => setQuestion(current => ({
    ...current, questionId: "observed", requiresCaptureDisplay: true,
    reviewedCaptures: [...current.reviewedCaptures, ...current.visualReview.groups[1].captures.slice(1)],
  }));
  window.showGenericReview = () => setQuestion(current => {
    const generic = { ...current };
    delete generic.visualReview;
    return { ...generic, reviewedCaptures: current.reviewedCaptures || [] };
  });
  window.showReplay = evidence => setQuestion(current => evidence.questionId ? evidence : ({
    ...current, ...evidence, questionId: "diagnostic", question: "Diagnostic image display test",
    visualReview: undefined, requiresCaptureDisplay: true,
  }));
  async function onAnswerQuestion(questionId, optionId, value, displayedCaptureUris) {
    if (window.failNextAnswer) {
      window.failNextAnswer = false;
      throw new Error("Network error");
    }
    setAnswer({ questionId, optionId, value, displayedCaptureUris });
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
    contents: 'export const initReactI18next={type:"3rdParty",init(){}}; export const useTranslation=()=>({i18n:{language:"en-US",resolvedLanguage:"en-US"},t:(key,fallback,vars)=>String({"chat.imageUnavailable":"Image unavailable","questionCard.title":"Visual review","questionCard.label":"Agent question","questionCard.visualCheckpoint.options.pass":"Approve","questionCard.visualCheckpoint.options.fail":"Needs changes","questionCard.visualCheckpoint.notePlaceholder":"Describe what needs changing...","questionCard.visualReview.pendingGroups":"Needs review: {{groups}}","questionCard.visualReview.groupsLabel":"Photo groups","questionCard.visualReview.additionalCaptures":"Other review photos","questionCard.visualReview.requestReview":"Review now","questionCard.visualReview.reviewRequested":"Sent","questionCard.customPlaceholder":"Type another answer...","questionCard.replyInChat":"Reply in chat","common.cancel":"Cancel","common.expand":"Details","chat.send":"Send","questionCard.skip":"Skip","questionCard.skipAnswer":"Skipped"}[key]|| (typeof fallback==="string"?fallback:key)).replace(/{{(\\w+)}}/g,(_,name)=>vars?.[name]??"{{"+name+"}}")});',
      loader: "js",
    }));
  } }],
});
const script = await fs.readFile(bundle, "utf8");
const styleFiles = await fs.readdir(path.join(root, "dist", "assets")).catch(() => []);
const styleName = styleFiles.find(name => /^styles-.*\.css$/.test(name));
const css = styleName ? await fs.readFile(path.join(root, "dist", "assets", styleName), "utf8") : "";
const server = createServer((_request, response) => { response.writeHead(200, { "content-type": "text/html" }); response.end(`<style>${css}</style><div id="root"></div><script>${script}</script>`); });
server.listen(0, "127.0.0.1");
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  const pngBase64 = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 720;
    canvas.height = 500;
    const context = canvas.getContext("2d");
    const sky = context.createLinearGradient(0, 0, 720, 500);
    sky.addColorStop(0, "#7f9cad");
    sky.addColorStop(1, "#d5bdb0");
    context.fillStyle = sky;
    context.fillRect(0, 0, 720, 500);
    context.fillStyle = "#e6c6ad";
    context.beginPath();
    context.ellipse(366, 153, 83, 102, 0, 0, Math.PI * 2);
    context.fill();
    context.fillStyle = "#3d3143";
    context.beginPath();
    context.ellipse(366, 109, 88, 80, 0, Math.PI, Math.PI * 2);
    context.fill();
    context.fillRect(278, 104, 26, 105);
    context.fillRect(428, 104, 26, 105);
    context.fillStyle = "#536b85";
    context.beginPath();
    context.moveTo(291, 248);
    context.quadraticCurveTo(366, 214, 441, 248);
    context.lineTo(545, 500);
    context.lineTo(187, 500);
    context.closePath();
    context.fill();
    context.fillStyle = "#e3d9cf";
    context.beginPath();
    context.moveTo(332, 239);
    context.lineTo(366, 292);
    context.lineTo(400, 239);
    context.lineTo(425, 500);
    context.lineTo(307, 500);
    context.closePath();
    context.fill();
    return canvas.toDataURL("image/png").split(",")[1];
  });
  await page.clock.install();
  const reads = [];
  let expired = "";
  await page.route("**/api/app/agent/resource-image", async (route) => {
    const { uri, clientTurnId } = route.request().postDataJSON();
    reads.push([uri, clientTurnId]);
    if (expired === uri) return route.fulfill({ status: 404 });
    if (replay?.images[uri]) return route.fulfill({ json: replay.images[uri] });
    await route.fulfill({ json: {
      uri, mimeType: "image/png", sha256: "a".repeat(64),
      pngBase64,
    } });
  });
  await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.locator('[data-question-capture-previews] img').first().waitFor();
  const evidenceDir = process.env.VRCFORGE_UI_EVIDENCE_DIR;
  if (evidenceDir) {
    await fs.mkdir(evidenceDir, { recursive: true });
    await page.locator("[data-chat-question-dock]").screenshot({ path: path.join(evidenceDir, "visual-review-wide.png") });
  }
  assert.equal(await page.locator('[data-question-capture-previews] img').count(), 2,
    "the selected group shows its linked front and detail photos");
  assert.equal(await page.locator("[data-question-capture-previews]").count(), 1, "group photos share the featured gallery");
  const viewTabs = page.getByRole("tab");
  assert.equal(await viewTabs.count(), 2, "the group without a photo does not create an empty tab");
  assert.equal(await viewTabs.nth(1).getAttribute("aria-selected"), "true", "the first capture in the ordered evidence list selects its group");
  await viewTabs.nth(0).click();
  assert.equal(await page.getByRole("tab").count(), 2, "switching groups keeps the complete photo tab list available");
  await page.getByRole("tab").nth(1).click();
  await page.locator("[data-question-capture-featured]").waitFor();
  assert.equal(await page.locator("[data-visual-review-evidence]").count(), 1);
  assert.equal(await page.getByRole("button", { name: /Approve/ }).count(), 1);
  assert.equal(await page.getByRole("button", { name: /Needs changes/ }).count(), 1);
  assert.equal(await page.getByRole("button", { name: "Uncertain", exact: true }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Later", exact: true }).count(), 0);
  assert.equal(await page.getByText("Completed", { exact: true }).count(), 0, "visual review omits the internal handoff summary");
  assert.equal(await page.getByText("Please operate this", { exact: true }).count(), 0);
  assert.equal(await page.getByText("Then the agent will continue", { exact: true }).count(), 0);
  const approveBounds = await page.getByRole("button", { name: /Approve/ }).boundingBox();
  const adjustBounds = await page.getByRole("button", { name: /Needs changes/ }).boundingBox();
  assert.equal(approveBounds.height, adjustBounds.height, "Approve and Needs changes use the same button height");
  await page.setViewportSize({ width: 390, height: 844 });
  const noticeBounds = await page.locator("[data-visual-review-notice]").boundingBox();
  const reviewButtonBounds = await page.locator("[data-visual-review-followup]").boundingBox();
  assert.ok(reviewButtonBounds.x > noticeBounds.x && reviewButtonBounds.y < noticeBounds.y + noticeBounds.height
    && reviewButtonBounds.y + reviewButtonBounds.height > noticeBounds.y,
    "the follow-up action stays beside the shortened warning on a narrow screen");
  if (evidenceDir) await page.locator("[data-chat-question-dock]").screenshot({ path: path.join(evidenceDir, "visual-review-narrow.png") });
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.locator("[data-question-capture-previews] button").first().click({ timeout: 2500 });
  const preview = page.getByRole("dialog");
  await preview.getByRole("img", { name: "front" }).waitFor();
  await page.clock.fastForward(31_000);
  assert.equal(await preview.count(), 1, "the question stays open while the user inspects an image");
  assert.equal(await page.locator("[data-answer]").textContent(), "", "previewing a capture never answers the question");
  await preview.getByRole("button", { name: "chat.closeImagePreview" }).click();
  await preview.waitFor({ state: "detached" });
  await page.evaluate(() => window.markCaptureUnavailable());
  await page.locator("[data-question-capture-unavailable]").waitFor();
  assert.equal(await page.getByRole("button", { name: /Approve/ }).isDisabled(), true, "a missing requested capture cannot pass");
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
  await page.getByRole("button", { name: /Needs changes/ }).click();
  const input = page.getByPlaceholder("Describe what needs changing...");
  assert.equal(await page.locator("[data-answer]").textContent(), "", "selecting a rejection opens feedback without sending it");
  assert.equal(await page.getByRole("button", { name: "Send", exact: true }).count(), 1, "the selected adjustment has an explicit send action");
  assert.equal(await input.evaluate((element) => element.tagName), "TEXTAREA");
  if (evidenceDir) await page.locator("[data-chat-question-dock]").screenshot({ path: path.join(evidenceDir, "visual-review-feedback-editor.png") });
  await input.fill("The foot still needs a closer check.");
  await input.press("Enter");
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()), {
    questionId: "visual-1", optionId: "request-adjustment", value: "The foot still needs a closer check.",
  }, "the answer stores only the user's feedback and keeps the original option ID");
  assert.equal(await page.getByRole("region", { name: "questionCard.label" }).count(), 0);

  await page.reload();
  await page.getByRole("button", { name: /Needs changes/ }).click();
  await input.fill("A draft that should stay unsent.");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  assert.equal(await page.locator("[data-answer]").textContent(), "", "Cancel exits feedback without submitting it");
  assert.equal(await page.locator("[data-visual-adjustment-editor]").count(), 0);
  await page.getByRole("button", { name: /Needs changes/ }).click();
  await page.getByRole("button", { name: "Send", exact: true }).click();
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()), {
    questionId: "visual-1", optionId: "request-adjustment", value: "A draft that should stay unsent.",
  }, "after reopening, Send submits the retained feedback");

  await page.reload();
  await page.getByRole("button", { name: /Needs changes/ }).click();
  await page.getByRole("button", { name: "Send", exact: true }).click();
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()), {
    questionId: "visual-1", optionId: "request-adjustment", value: "",
  }, "a bare visual rejection reaches the clarification handler with empty feedback");
  await page.reload();
  await page.getByRole("button", { name: /Needs changes/ }).click();
  await input.fill("Shoulder is clear; feet still need review.");
  await page.evaluate(() => { window.failNextAnswer = true; });
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await page.getByText("Network error", { exact: true }).waitFor();
  assert.equal(await page.locator("[data-answer]").textContent(), "");
  await page.getByRole("button", { name: "questionCard.retry" }).click();
  const retriedAnswer = JSON.parse(await page.locator("[data-answer]").textContent());
  assert.equal(retriedAnswer.value, "Shoulder is clear; feet still need review.", "Retry keeps the user's exact adjustment text");
  await page.reload();
  await page.getByRole("button", { name: /Approve/ }).click();
  assert.equal(JSON.parse(await page.locator("[data-answer]").textContent()).optionId, "approve-outfit",
    "approval remains a direct confirmation");

  await page.reload();
  await page.evaluate(() => window.requireDisplay());
  const approve = page.getByRole("button", { name: /Approve/ });
  await page.getByRole("img", { name: "detail" }).waitFor();
  assert.equal(await approve.isDisabled(), true, "the side group has not displayed on this card");
  await page.getByRole("tab").first().click();
  await approve.click({ timeout: 4000 });
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()).displayedCaptureUris,
    [front, side, observation], "all displayed resources belong to this exact card");

  await page.reload();
  await page.evaluate(() => window.showGenericReview());
  await page.locator("[data-question-capture-featured]").waitFor();
  assert.equal(await page.locator("[data-visual-review-evidence]").count(), 1,
    "a general visual checkpoint uses the shared photo gallery");
  assert.ok((await page.locator("[data-question-capture-featured]").boundingBox()).height > 250,
    "the general visual review leads with a large photo");
  const questionDock = page.locator("[data-chat-question-dock]");
  assert.notEqual(await questionDock.evaluate(element => getComputedStyle(element).overflowY), "auto",
    "the question card does not add a nested vertical scrollbar");
  assert.equal(await questionDock.evaluate(element => [...element.querySelectorAll("*")].filter(child => {
    const style = getComputedStyle(child);
    return ["auto", "scroll"].includes(style.overflowY) && child.scrollHeight > child.clientHeight;
  }).length), 0, "the question card has no nested vertical scroll areas");
  if (evidenceDir) await page.screenshot({ path: path.join(evidenceDir, "visual-review-general.png"), fullPage: true });
  await page.reload();
  await page.locator("[data-visual-review-followup]").click();
  assert.deepEqual(JSON.parse(await page.locator("[data-answer]").textContent()), {
    questionId: "visual-1", optionId: "custom", value: "Please review the lower area and attach a closer photo.",
  }, "the pending-question action submits the exact backend follow-up through answer(custom, message)");
  await page.reload();
  await page.locator("[data-question-capture-previews] img").first().waitFor();
  const captureDeadline = Date.now() + 4000;
  while (Date.now() < captureDeadline && ![front, observation, side].every(uri => reads.some(([loaded]) => loaded === uri))) {
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  assert.ok(reads.some(([uri, clientTurnId]) => uri === front && clientTurnId === "turn-first"));
  assert.ok(reads.some(([uri, clientTurnId]) => uri === observation && clientTurnId === "turn-first"),
    "runtime-observation frames use the authenticated image path");
  assert.ok(reads.some(([uri, clientTurnId]) => uri === side && clientTurnId === "turn-extra"),
    "the unarchived reviewed capture is retained once");
  const start = reads.length;
  await page.evaluate(() => window.showPair());
  await page.getByRole("button", { name: "questionCard.next" }).click();
  assert.equal(await page.getByRole("tab").count(), 2, "the next question has its own visual groups");
  await page.locator("[data-question-capture-featured]").waitFor();
  await page.getByRole("img", { name: "side" }).waitFor();
  await page.getByRole("button", { name: "questionCard.previous" }).click();
  await page.getByRole("img", { name: "front" }).waitFor();
  await page.getByRole("button", { name: /Approve/ }).click();
  await page.locator("[data-question-capture-previews] button").click();
  await preview.getByRole("img", { name: "side" }).waitFor();
  assert.deepEqual(reads.slice(start), [[side, "turn-second"]],
    "two questions sharing an action show only their own frame, and a frame that was already loaded is not fetched again");
  if (replay) {
    const { sessionId, reviewedCaptures } = replay;
    assert.ok(reviewedCaptures.length);
    expired = reviewedCaptures[0].resourceUri;
    await page.reload();
    await page.evaluate(evidence => window.showReplay(evidence), replay.pendingQuestion || { sessionId, reviewedCaptures });
    const retry = page.locator("[data-chat-image-retry]").first();
    await retry.waitFor({ timeout: 6000 });
    assert.ok(await approve.isDisabled());
    if (evidenceDir) await page.screenshot({ path: path.join(evidenceDir, "diagnostic-unavailable.png"), fullPage: true });
    expired = "";
    await retry.click();
    await page.waitForFunction(() => document.querySelector("[data-question-capture-previews] img") &&
      Array.from(document.querySelectorAll("[data-question-capture-previews] img")).every(img => img.naturalWidth > 0));
    await page.waitForFunction(() => Array.from(document.querySelectorAll("button")).some(b => b.textContent.includes("Approve") && !b.disabled));
    assert.ok(reviewedCaptures.every(c => reads.some(([uri]) => uri === c.resourceUri)));
    assert.equal(await page.locator("[data-answer]").textContent(), "", "display replay never submits an answer");
    if (evidenceDir) await page.screenshot({ path: path.join(evidenceDir, "diagnostic-restored.png"), fullPage: true });
    console.log(replay.pendingQuestion ? "Pending card" : "Diagnostic replay", "loaded", reviewedCaptures.length,
      "original images after 404 and retry, no verdict");
  }
  console.log("visual checkpoint question UI: dismissal/reopen without answer, every choice closes the question, retry preserves answer, image preview passed");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
  await fs.rm(temp, { recursive: true, force: true });
}
