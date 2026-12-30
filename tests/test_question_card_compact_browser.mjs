import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const root = process.cwd();
const temp = await fs.mkdtemp(path.join(root, "tests", ".question-card-compact-"));
const bundle = path.join(temp, "bundle.mjs");
const entry = `
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { AgentQuestionCard } from ${JSON.stringify(path.join(root, "src/components/chat/agent-question-card.tsx"))};
import { useQuestionDockPresentation } from ${JSON.stringify(path.join(root, "src/lib/chat-question-dock.ts"))};

const initialQuestions = [
  { questionId: "q-one", header: "First question", status: "pending", question: "Choose or write the first answer", options: [
    { id: "yes", label: "Yes", value: "yes" }, { id: "no", label: "No", value: "no" },
  ] },
  { questionId: "q-two", header: "Second question", status: "pending", question: "Choose or write the second answer", options: [
    { id: "later", label: "Later", value: "later" }, { id: "skip-choice", label: "Skip choice", value: "skip-choice" },
  ] },
];

function Fixture() {
  const [questions, setQuestions] = useState(initialQuestions);
  const [lastAction, setLastAction] = useState(null);
  const [replyQuestionId, setReplyQuestionId] = useState("");
  const [failedOnce, setFailedOnce] = useState(false);
  const [reveal, setReveal] = useState();

  async function onAnswerQuestion(questionId, choice, value) {
    const optionId = choice.selectedOptionId ?? choice.answerAction;
    setLastAction({ questionId, optionId, value });
    if (questionId === "q-one" && optionId === "custom" && !failedOnce) {
      setFailedOnce(true);
      throw new Error("simulated send failure");
    }
    setQuestions((current) => current.map((question) => question.questionId === questionId ? { ...question, status: "answered" } : question));
  }

  return React.createElement("main", null,
    React.createElement("output", { "data-action": true }, lastAction ? JSON.stringify(lastAction) : ""),
    React.createElement("output", { "data-reply-question": true }, replyQuestionId),
    React.createElement("button", { onClick: () => setReveal({ questionId: "q-one" }) }, "Open from conversation"),
    React.createElement(AgentQuestionCard, {
      questions,
      reveal,
      onAnswerQuestion,
      onReplyInChat: setReplyQuestionId,
    }),
  );
}

function SpeechFixture() {
  const [question] = useState(() => ({ ...initialQuestions[0], createdAt: new Date().toISOString() }));
  const [reveal, setReveal] = useState();
  const [conversation, setConversation] = useState([]);
  const [dismissed, setDismissed] = useState(0);
  const selected = useQuestionDockPresentation({
    chatId: "owner", sessionId: "owner-session", questions: [question], liveQuestions: [question],
    reveal, conversation, onSpeechDismissed: () => setDismissed((count) => count + 1),
  });
  window.speechEvent = (event) => setConversation((items) => [...items, { id: event.id, type: "timeline_event", event: {
    timestamp: new Date(Date.now() + 500).toISOString(), clientTurnId: "turn-owner", sessionId: "owner-session", ...event,
  } }]);
  window.speechStream = (text) => setConversation((items) => [...items, { id: "live-text", type: "streaming",
    clientTurnId: "turn-new", sessionId: "owner-session", text,
  }]);
  return React.createElement("main", null,
    React.createElement("output", { "data-speech-dismissals": true }, dismissed),
    React.createElement("button", { onClick: () => setReveal({ questionId: question.questionId }) }, "Open same question"),
    React.createElement(AgentQuestionCard, { questions: selected ? [selected] : [], reveal, onAnswerQuestion: () => {} }),
  );
}

const app = createRoot(document.getElementById("root"));
app.render(React.createElement(Fixture));
window.startSpeechFixture = () => app.render(React.createElement(SpeechFixture));
`;

await build({
  stdin: { contents: entry, resolveDir: root, sourcefile: "question-card-compact-entry.mjs" },
  outfile: bundle, bundle: true, format: "iife", platform: "browser",
  plugins: [{ name: "question-card-mocks", setup(plugin) {
    plugin.onResolve({ filter: /^react-i18next$/ }, () => ({ path: "translation", namespace: "question-card" }));
    plugin.onResolve({ filter: /^lucide-react$/ }, () => ({ path: "icons", namespace: "question-card" }));
    plugin.onLoad({ filter: /.*/, namespace: "question-card" }, (args) => ({
      contents: args.path === "translation"
        ? 'export const useTranslation=()=>({t:(key,fallback)=>({"questionCard.label":"Agent question","questionCard.title":"Question","questionCard.previous":"Previous","questionCard.next":"Next","questionCard.position":"{{current}} of {{total}}","questionCard.customPlaceholder":"Type another answer...","chat.send":"Send","questionCard.skip":"Skip","questionCard.skipAnswer":"Skipped","questionCard.retry":"Retry","questionCard.replyInChat":"Reply in chat"}[key]||fallback||key)});'
        : 'export const Check=()=>null; export const ChevronLeft=()=>null; export const ChevronRight=()=>null; export const Hand=()=>null; export const HelpCircle=()=>null; export const Pencil=()=>null; export const X=()=>null; export const Minus=()=>null; export const Plus=()=>null;',
      loader: "js",
    }));
  } }],
});

const script = await fs.readFile(bundle, "utf8");
const server = createServer((_request, response) => {
  response.writeHead(200, { "content-type": "text/html" });
  response.end(`<div id="root"></div><script>${script}</script>`);
});
server.listen(0, "127.0.0.1");

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage();
  await page.clock.install();
  page.setDefaultTimeout(5000);
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.clock.runFor(30_000);
  assert.equal(await page.getByPlaceholder("Type another answer...").count(), 1, "idle time does not close a pending question");
  await page.getByRole("button", { name: "Open from conversation" }).click();
  const custom = page.getByPlaceholder("Type another answer...");
  assert.equal(await custom.evaluate((element) => element.tagName), "INPUT", "custom replies use one line");
  await custom.fill("工程里面有".repeat(200));
  await custom.press("End");
  const longInput = await custom.evaluate((element) => ({ scrollLeft: element.scrollLeft, clientWidth: element.clientWidth, scrollWidth: element.scrollWidth }));
  assert.ok(longInput.scrollWidth > longInput.clientWidth && longInput.scrollLeft > 0, "long replies continue horizontally within the single line");

  assert.equal(await page.getByText("Recommended", { exact: true }).count(), 0, "ordinary options do not imply a recommendation");
  assert.equal(await page.locator('input[type="file"]').count(), 0, "ask questions stay text-only");
  assert.equal(await page.getByRole("button", { name: "Reply in chat", exact: true }).count(), 1, "shared composer handoff remains available");

  await custom.fill("draft one");
  await page.getByRole("button", { name: "Next", exact: true }).click();
  assert.equal(await page.getByPlaceholder("Type another answer...").inputValue(), "", "the second question starts with its own draft");
  await page.getByPlaceholder("Type another answer...").fill("draft two");
  await page.getByRole("button", { name: "Previous", exact: true }).click();
  assert.equal(await page.getByPlaceholder("Type another answer...").inputValue(), "draft one", "first draft survives pagination");
  await page.getByRole("button", { name: "Next", exact: true }).click();
  assert.equal(await page.getByPlaceholder("Type another answer...").inputValue(), "draft two", "second draft survives pagination");

  await page.getByRole("button", { name: "Previous", exact: true }).click();
  await custom.dispatchEvent("keydown", { key: "Enter", code: "Enter", isComposing: true });
  assert.equal(await page.locator("[data-action]").textContent(), "", "IME confirmation must not send an answer");
  await custom.press("Shift+Enter");
  assert.doesNotMatch(await custom.inputValue(), /\n/, "Shift+Enter keeps the reply on one line");
  assert.equal(await page.locator("[data-action]").textContent(), "", "Shift+Enter must not send an answer");
  await custom.fill("draft one");
  await custom.press("Enter");
  await page.getByRole("alert").waitFor();
  assert.equal(await custom.inputValue(), "draft one", "failed submission keeps the draft for retry");
  assert.match(await page.getByRole("alert").textContent(), /simulated send failure/);
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  const retried = JSON.parse(await page.locator("[data-action]").textContent());
  assert.deepEqual(retried, { questionId: "q-one", optionId: "custom", value: "draft one" }, "retry resends the preserved draft");

  await page.getByRole("button", { name: "Skip", exact: true }).click();
  const skipped = JSON.parse(await page.locator("[data-action]").textContent());
  assert.deepEqual(skipped, { questionId: "q-two", optionId: "skip", value: "Skipped" }, "Skip answers the remaining question");
  assert.equal(await page.getByRole("button", { name: "Skip", exact: true }).count(), 0, "answered questions leave the pending card");

  await page.evaluate(() => window.startSpeechFixture());
  const dock = page.locator("[data-chat-question-dock]");
  const pendingDraft = dock.getByPlaceholder("Type another answer...");
  await dock.waitFor();
  await pendingDraft.fill("A pending draft");
  await page.evaluate(() => window.speechEvent({ id: "tool", kind: "tool_call", payload: { summary: "Tool activity" } }));
  await page.evaluate(() => window.speechEvent({ id: "repeat", kind: "assistant", payload: { summary: "Choose or write the first answer" } }));
  await page.evaluate(() => window.speechEvent({ id: "other", kind: "assistant", sessionId: "other-session", payload: { summary: "Another conversation speaks" } }));
  assert.equal(await pendingDraft.inputValue(), "A pending draft", "tools, the same prompt, and other chats do not close the question");
  await page.evaluate(() => window.speechEvent({ id: "speech", kind: "assistant", payload: { summary: "I will continue with the preliminary checks" } }));
  await dock.waitFor({ state: "hidden" });
  assert.equal(await page.locator("[data-speech-dismissals]").textContent(), "1");
  await page.getByRole("button", { name: "Open same question" }).click();
  assert.equal(await pendingDraft.inputValue(), "A pending draft", "manual reveal resets the speech baseline and restores that question's draft");
  await page.evaluate(() => window.speechStream("The next live reply has begun"));
  await dock.waitFor({ state: "hidden" });
  assert.equal(await page.locator("[data-speech-dismissals]").textContent(), "2");
  console.log("question card browser regression: draft isolation, retries, explicit reveal, and owning Agent speech passed");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
  const cleanupTarget = await fs.realpath(temp);
  assert.ok(cleanupTarget.startsWith(path.join(await fs.realpath(path.join(root, "tests")), ".question-card-compact-")));
  await fs.rm(cleanupTarget, { recursive: true, force: true });
}
