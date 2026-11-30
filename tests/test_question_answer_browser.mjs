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
  const [question, setQuestion] = useState({ questionId: "q-browser", status: "pending", header: "Repair avatar", question: "Choose a repair", options: [{ id: "safe", label: "Safe repair", value: "Safe repair" }] });
  const [answer, setAnswer] = useState("");
  const [calls, setCalls] = useState(0);
  const [fail, setFail] = useState(true);
  async function answerQuestion(_id, _optionId, value) {
    setCalls((count) => count + 1);
    await new Promise((resolve) => setTimeout(resolve, 40));
    if (fail) { setFail(false); throw new Error("temporary answer failure"); }
    setAnswer(value); setQuestion((current) => ({ ...current, status: "answered", runtimeContinuation: { status: "running", turnId: "turn-browser" } }));
  }
  return React.createElement("main", null,
    React.createElement("output", { "data-answer-calls": calls }, String(calls)),
    React.createElement("div", { "data-answer-item": true }, answer ? "Repair avatar\\n\\n" + answer : ""),
    React.createElement(AgentQuestionCard, { questions: [question], onAnswerQuestion: answerQuestion })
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
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const answer = page.getByRole("button", { name: "Safe repair" });
  await answer.click();
  await page.getByRole("alert").waitFor();
  assert.equal(await page.getByRole("region", { name: "Agent question" }).count(), 1, "failed answer must retain retryable card");
  await page.getByRole("button", { name: "Retry" }).click();
  await page.locator("[data-answer-item]").filter({ hasText: "Repair avatar" }).waitFor();
  assert.equal(await page.getByRole("region", { name: "Agent question" }).count(), 0, "successful answer must remove card");
  assert.equal(await page.locator("[data-question-continuation-status]").count(), 0, "successful answer must not leave a question-specific running frame");
  assert.equal(await page.locator("[data-answer-calls]").textContent(), "2", "retry must be the only second answer call");
  console.log("question answer browser: failure retains Retry; success stores answer and removes card without a continuation frame");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}
