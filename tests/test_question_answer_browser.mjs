// Real browser regression for question-card settlement, retry, and duplicate-answer protection.
import assert from "node:assert/strict";
import path from "node:path";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { build } from "esbuild";

const root = process.cwd();
const helper = await build({
  entryPoints: [path.join(root, "src/lib/question-answer.ts")], bundle: true, format: "esm", platform: "node", write: false,
});
const { questionAnswerItem } = await import(`data:text/javascript;base64,${Buffer.from(helper.outputFiles[0].contents).toString("base64")}`);
const answer = questionAnswerItem({ questionId: "q-browser", header: "  Repair avatar  ", question: "Choose a repair" }, "Safe repair", [
  { id: "attachment-1", name: "review.png", size: 42, type: "image/png", dataUrl: "data:image/png;base64,AA==" },
]);
assert.deepEqual(answer, {
  id: "question-answer-q-browser-0", type: "question_answer", questionId: "q-browser", header: "Repair avatar", question: "Choose a repair", text: "Safe repair", revision: 0,
  attachments: [{ id: "attachment-1", name: "review.png", size: 42, type: "image/png", dataUrl: "data:image/png;base64,AA==" }],
});
assert.equal(questionAnswerItem({ questionId: "q-browser", question: "Choose a repair" }, "Safe repair").header, undefined,
  "a missing header leaves the full question in its dedicated field only");
const entry = `
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { AgentQuestionCard } from ${JSON.stringify(path.join(root, "src/components/chat/agent-question-card.tsx"))};
import { initializeI18n } from ${JSON.stringify(path.join(root, "src/i18n.ts"))};
function Fixture() {
  const [questions, setQuestions] = useState([
    { questionId: "q-browser", status: "pending", header: "Repair avatar", question: "Choose a repair", options: [{ id: "safe", label: "Safe repair", value: "Safe repair" }] },
    { questionId: "q-second", status: "pending", header: "Second question", question: "What should happen next?", options: [{ id: "continue", label: "Continue", value: "Continue" }] },
  ]);
  const [answers, setAnswers] = useState([]);
  const [calls, setCalls] = useState(0);
  const [holdFirst, setHoldFirst] = useState(true);
  const [failCustom, setFailCustom] = useState(true);
  async function answerQuestion(id, _optionId, value) {
    setCalls((count) => count + 1);
    if (holdFirst && id === "q-browser") {
      setHoldFirst(false);
      await new Promise((_resolve, reject) => { window.releaseFirstAnswer = () => reject(new Error("temporary answer failure")); });
    }
    if (failCustom && id === "q-second" && value === "Use the safe path") {
      setFailCustom(false);
      await new Promise((_resolve, reject) => { window.releaseCustomAnswer = () => reject(new Error("temporary custom answer failure")); });
    }
    setAnswers((current) => [...current, { id, value, header: questions.find(item => item.questionId === id).header }]);
    setQuestions((current) => current.map((item) => item.questionId === id
      ? { ...item, status: "answered", runtimeContinuation: { status: "running", turnId: "run-" + id } } : item));
  }
  return React.createElement("main", null,
    React.createElement("output", { "data-answer-calls": calls }, String(calls)),
    React.createElement("div", { "data-answer-item": true }, answers.map((item) => item.header + " " + item.value).join("; ")),
    React.createElement(AgentQuestionCard, { questions, onAnswerQuestion: answerQuestion })
  );
}
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(React.createElement(Fixture)));
`;
const bundle = await build({
  stdin: { contents: entry, resolveDir: root, sourcefile: "question-answer-browser-entry.mjs" },
  bundle: true, format: "iife", platform: "browser", write: false,
  define: { "import.meta.url": JSON.stringify("http://127.0.0.1/fixture.js") },
});
const script = bundle.outputFiles[0].text;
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
  const page = await browser.newPage({ locale: "en-US" });
  page.setDefaultTimeout(4000);
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.getByRole("button", { name: "Next question" }).click();
  const customReply = page.getByRole("textbox", { name: "Or write your own reply" });
  await customReply.fill("Use the safe path");
  await customReply.press("Enter");
  await page.getByText("Choose a repair", { exact: true }).waitFor();
  assert.equal(await page.getByText("What should happen next?", { exact: true }).count(), 0,
    "the selected question leaves the card while its answer request is pending");
  await page.evaluate(() => window.releaseCustomAnswer());
  await page.getByRole("alert").waitFor();
  assert.equal(await page.getByRole("textbox", { name: "Or write your own reply" }).inputValue(), "Use the safe path",
    "a failed custom reply restores the selected question with its draft");
  await page.getByRole("button", { name: "Retry" }).click();
  await page.locator("[data-answer-item]").filter({ hasText: "Second question Use the safe path" }).waitFor();
  assert.equal(await page.getByRole("region", { name: "Agent question" }).count(), 1, "answering one question leaves the other question available");
  assert.equal(await page.getByText("Choose a repair").count(), 1, "failure returns to the original question even when another question remains");
  assert.equal(await page.locator("[data-question-continuation-status]").count(), 0, "settled answer leaves no running frame");
  assert.equal(await page.locator("[data-answer-calls]").textContent(), "2", "retry must be the only second answer call");
  await page.getByRole("button", { name: "Safe repair" }).click();
  await page.waitForFunction(() => !document.querySelector("section[aria-label='Agent question']"));
  await page.evaluate(() => window.releaseFirstAnswer());
  await page.getByRole("alert").waitFor();
  await page.getByText("Choose a repair", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Retry" }).click();
  await page.locator("[data-answer-item]").filter({ hasText: "Repair avatar Safe repair" }).waitFor();
  assert.equal(await page.locator("[data-answer-calls]").textContent(), "4", "each answer is submitted once; retries require an explicit action");
  assert.equal(await page.getByRole("region", { name: "Agent question" }).count(), 0, "the final question closes after its successful answer");
  console.log("question answer browser: immediate hide, multi-question failure recovery, draft retention and retry passed");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
