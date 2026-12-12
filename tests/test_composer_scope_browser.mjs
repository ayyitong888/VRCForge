import assert from "node:assert/strict";
import { build } from "esbuild";
import { chromium } from "playwright";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { useComposerDraft, useComposerDraftSubscription } from "./src/hooks/use-composer-draft";
    import { useComposerAttachments } from "./src/hooks/use-composer-attachments";
    import { useComposerPrediction } from "./src/hooks/use-composer-prediction";
    import { useChatInputPrediction } from "./src/hooks/use-chat-input-prediction";
    import { initializeI18n } from "./src/i18n";
    const endpoint = location.origin;
    const chats = {
      A: { id: "A", sessionId: "sa", items: [{ id: "a", type: "agent", response: {
        turnId: "ta", status: "completed", plan: { nextStep: "done", summary: "A answer" }
      } }] },
      B: { id: "B", sessionId: "sb", items: [] },
      C: { id: "C", sessionId: "sc", items: [] },
    };
    const readFile = FileReader.prototype.readAsArrayBuffer;
    FileReader.prototype.readAsArrayBuffer = function(file) {
      if (file.name === "slow.txt") window.releaseFile = () => readFile.call(this, file);
      else readFile.call(this, file);
    };
    function Fixture() {
      const [id, switchChat] = useState("A");
      const draft = useComposerDraft(id, "", true, "", undefined, false);
      const { addComposerFiles, hasPendingFiles } = useComposerAttachments({
        scope: draft.scope, setAttachments: draft.setAttachments, reserveAttachmentAppend: draft.reserveAttachmentAppend,
        endpoint, activeChatId: id, readComposerAttachments: () => draft.read().attachments,
        cancelPrediction: () => prediction.cancelPrediction(),
      });
      const prediction = useComposerPrediction({
        // C's receipt arrives before history refresh. Only the completion path can see its new reply.
        endpoint, activeChatId: id, chat: id === "C" ? {...chats.C, items: []} : chats[id],
        getChatById: key => chats[key],
        enabled: true, visible: true, busy: false, provider: "fixture", model: "fixture",
        scopedQuestions: [], scopedApprovals: [], questions: [], approvals: [],
        hasQueue: () => false, hasPendingFiles, readChatDraft: draft.readChatDraft,
      });
      const value = useComposerDraftSubscription(draft.store, draft.scope, draft.read());
      const suggestion = useChatInputPrediction({ ...prediction.predictionOptions,
        hasDraft: Boolean(value.input || value.attachments.length) });
      window.complete = (turnId, resumed) => {
        const receipt = prediction.beginPredictionSubmission()(id);
        chats[id].items = [{id: turnId, type: "agent", response: {
          turnId, status: "completed", plan: { nextStep: "done", summary: turnId }
        }}];
        if (resumed) prediction.onPredictionResume({
          turnId, sessionId: chats[id].sessionId, startedAt: new Date().toISOString(),
        }, id, true);
        else receipt("answer", chats[id].sessionId, turnId);
      };
      window.switchChat = switchChat;
      window.pick = name => addComposerFiles([new File([name], name, { type: "text/plain" })]);
      window.resume = () => prediction.onPredictionResume({
        turnId: "ta", sessionId: "sa", startedAt: new Date().toISOString()
      }, "A", true);
      return <><input value={value.input} onChange={e => { suggestion.onInputActivity(); draft.setInput(e.target.value); }} />
        <output data-chat={id} data-loading={String(hasPendingFiles())} data-suggestion={suggestion.suggestion || ""}>
          {value.attachments.map(a => a.name).join(",")}
        </output></>;
    }
    void initializeI18n().then(() => createRoot(document.querySelector("main")).render(<Fixture />));
  ` },
  bundle: true, write: false, jsx: "automatic",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
const pending = Promise.withResolvers();
try {
  const page = await browser.newPage();
  const requests = [];
  const tails = [];
  await page.route("**/*", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({ contentType: "text/html", body: "<main></main>" });
    requests.push(path);
    if (path.endsWith("/input-prediction")) {
      tails.push(route.request().postDataJSON().assistant_tail);
      await pending.promise;
    }
    await route.fulfill({ json: { suggestion: tails.at(-1) + " suggestion" } }).catch(() => {});
  });
  await page.goto("http://127.0.0.1:1420/");
  const started = page.waitForRequest(r => r.url().endsWith("/input-prediction"));
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  assert.equal((await started).postDataJSON().assistant_tail, "A answer");
  const input = page.locator("input");
  const output = page.locator("output");
  await input.fill("中文草稿");
  await page.evaluate(async () => {
    window.slow = window.pick("slow.txt");
    await window.pick("fast.txt");
    window.switchChat("B");
  });
  await page.locator('output[data-chat="B"]').waitFor({ state: "attached" });
  assert.equal(await output.getAttribute("data-loading"), "false", "A file cannot block B");
  assert.equal(await output.textContent(), "");
  assert.equal(await input.inputValue(), "");
  pending.resolve();
  await page.evaluate(async () => { window.releaseFile(); await window.slow; window.resume(); });
  assert.equal(await output.getAttribute("data-suggestion"), "");
  await input.fill("B draft");
  await page.evaluate(() => window.switchChat("A"));
  await page.locator('output[data-chat="A"][data-loading="false"]').waitFor({ state: "attached" });
  assert.equal(await output.textContent(), "slow.txt,fast.txt");
  assert.equal(await input.inputValue(), "中文草稿");
  assert.equal(await output.getAttribute("data-suggestion"), "");
  await page.evaluate(() => window.switchChat("B"));
  await page.locator('output[data-chat="B"]').waitFor({ state: "attached" });
  assert.equal(await input.inputValue(), "B draft");
  assert.equal(await output.textContent(), "");
  assert.deepEqual(requests, ["/api/app/chat/input-prediction", "/api/app/chat/input-prediction/cancel"]);
  await page.evaluate(() => window.switchChat("C"));
  await page.locator('output[data-chat="C"]').waitFor({state: "attached"});
  for (const turn of ["foreground", "resumed"]) {
    await page.evaluate(turn => window.complete(turn, turn === "resumed"), turn);
    await page.locator('output[data-suggestion="' + turn + ' suggestion"]').waitFor({state: "attached", timeout: 5000});
  }
  assert.deepEqual(tails, ["A answer", "foreground", "resumed"]);
  console.log("PASS scoped file order, cancelled prediction, foreground and resumed completion");
} finally {
  pending.resolve();
  await browser.close();
}
