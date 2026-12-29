import assert from "node:assert/strict";
import { mkdirSync, readFileSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { build } from "esbuild";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

const root = process.cwd();
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const css = (await postcss([tailwindcss(resolve(root, "tailwind.config.ts"))]).process(
  readFileSync(resolve(root, "src/styles.css"), "utf8").replace(
    '@import "./theme.css";',
    readFileSync(resolve(root, "src/theme.css"), "utf8"),
  ),
  { from: resolve(root, "src/styles.css") },
)).css;

const bundled = await build({
  stdin: {
    resolveDir: root,
    loader: "tsx",
    contents: `
import React, { useState, useRef } from "react";
import { createRoot } from "react-dom/client";
import { ChatWorkspace } from "./src/components/chat/chat-workspace";
import { ChatPresentation } from "./src/components/chat/chat-presentation";
import { ChatHistory } from "./src/components/chat/chat-history";
import { ChatAttention } from "./src/components/chat/chat-attention";
import { ChatInputDock } from "./src/components/chat/chat-input-dock";
import { initializeI18n } from "./src/i18n";
import { buildChatHistory } from "./src/lib/conversation-utils";
import { useComposerDraft } from "./src/hooks/use-composer-draft";
import { useWithdrawnInputs } from "./src/features/chat/turns/use-withdrawn-inputs";
import { prepareTurnRequest } from "./src/features/chat/turns/prepare-turn-request";
import { submitComposerTurn } from "./src/features/chat/turns/submit-composer-turn";
const noop = () => {};
function Fixture() {
  const [scenario, setScenario] = useState("cold");
  const [chat, setChat] = useState({ id: "owner", sessionId: "original", items: [] });
  const draft = useComposerDraft(chat.id, "", true, "", undefined, false);
  useWithdrawnInputs([chat], "fixture", draft.returnQueuedDraft, (_id, change) => setChat(change), error => { throw error; });
  window.replaceStoppedItems = items => {
    setScenario("stopped");
    setChat(current => ({ ...current, items }));
  };
  window.readDraft = draft.read;
  window.sent = window.sent || [];
  function submit(event) {
    event?.preventDefault();
    const outgoing = draft.read();
    return submitComposerTurn({
      ownerChatId: chat.id, owner: chat, message: outgoing.input, attachments: outgoing.attachments, deliveryMode: "steer",
    }, {
      getChatById: () => chat, finishSubmission: draft.beginSubmission(outgoing), reportFailure: error => { throw error; },
      submitTurn: async turn => {
        const prepared = prepareTurnRequest({ chat, chatId: chat.id, turn, startedAt: Date.now(), background: false, prepared: null, t: key => key });
        window.sent.push({ text: turn.text, attachments: prepared.requestAttachments.map(file => file.name),
          id: turn.id, sessionId: prepared.chatSessionId, history: prepared.history });
        return "started";
      },
    });
  }
  const [reminder, setReminder] = useState({});
  const conversationEndRef = useRef(null);
  window.setChatScenario = setScenario;
  window.setReminderFixture = setReminder;
  const conversation = scenario === "warm" || scenario === "ready"
    ? [{ id: "warm-user", type: "user", text: "Original cached conversation body" }]
    : scenario === "cancelled" ? [{ id: "cancelled", type: "user", text: "Withdrawn input", queuedFrom: true,
        composerQueued: true, queueStatus: "cancelled", queueEnvelope: { queueId: "followup_02" } }]
    : scenario === "stopped" ? chat.items : [];
  window.getModelHistory = () => buildChatHistory(conversation, (key) => key);
  const pending = scenario === "cold" || scenario === "warm";
  return <ChatPresentation
        conversation={conversation} resourceChatId={reminder.chatId}
        readOnlyHistory={scenario === "warm" || reminder.preview} agentQuestions={[]} onAnswerQuestion={noop}
        editingItemId="" runtimeRuns={[]} sessionHandoffSourceChatId=""
      >
        {({ history, dock, attention }) => (
          <ChatWorkspace
            history={<ChatHistory view={history} hasQueue={false}
              projectPromptTitle="New task welcome" conversationPending={pending}
              conversationPendingMessage="Loading selected conversation…" sending={false} backgroundGoalDeliveries={[]}
              backgroundGoalProviderWarnings={[]} onBackgroundGoalCatchUpRendered={noop}
              onBackgroundGoalProviderWarningsRendered={noop} onBackgroundGoalCatchUpDismiss={noop}
              conversationEndRef={conversationEndRef} onConversationMouseUp={noop} onConversationScroll={noop} onBeginReading={noop}
              showScrollToBottom={false} onScrollToBottom={noop} pendingApprovalForResponse={() => null}
              approvalActions={{}} latestRetryableItemId="warm-user" latestEditableUserItemId="warm-user" editingText=""
              editingAttachments={[]} onEditItemChangeText={noop} onEditItemRemoveAttachment={noop} onCopyItem={noop}
              onRetryItem={noop} onEditItem={noop} onEditItemSave={noop} onEditItemCancel={noop} onApprove={noop}
              onReject={noop} onModifyApproval={noop} onOpenDoctor={noop} onSaveOperationAsSkill={noop}
            />}
            dock={<ChatInputDock view={dock}
              composerDraftStore={draft.store} composerDraftScope={draft.scope} setInput={draft.setInput}
              sending={false} queueAllowed={false} onSubmit={submit} onSwitchMode={noop}
              commands={[]} actions={[]} onAction={noop} disabledReason={pending ? "Loading" : ""} attachments={[]}
              onAttachFiles={noop} onRemoveAttachment={noop} model="" activeGoal={null} goalEndpoint="" projects={[]}
              onBindProject={noop}
              onOpenModelSettings={() => { window.modelSettingsCount = (window.modelSettingsCount || 0) + 1; }}
              approvalActions={{}} scopedPendingApprovals={[]} onApprove={noop} onReject={noop} onModifyApproval={noop}
              attention={<ChatAttention view={attention}
                conversationPending={pending} activeGoal={null} onChangeGoalStatus={noop} compaction={reminder.compaction}
                selectedContextLimit={reminder.selectedContextLimit}
                onNewConversationWithHandoff={() => { window.handoffCount = (window.handoffCount || 0) + 1; }}
                onOpenModelSettings={() => { window.modelSettingsCount = (window.modelSettingsCount || 0) + 1; }}
                onRetryCompaction={() => { window.manualCompactCount = (window.manualCompactCount || 0) + 1; }}
              />}
            />}
          />
        )}
      </ChatPresentation>;
}
void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
`,
  },
  bundle: true,
  write: false,
  format: "iife",
  jsx: "automatic",
  platform: "browser",
});

const server = createServer((_request, response) => {
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end(`<style>${css}</style><main id="root"></main><script>${bundled.outputFiles[0].text.replaceAll("</script", "<\\/script")}</script>`);
});
await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ locale: "zh-CN", viewport: { width: 1100, height: 800 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()); });
  await page.goto(`http://127.0.0.1:${server.address().port}`);

  const loading = page.locator("[data-chat-transcript-loading]");
  const welcome = page.getByRole("heading", { name: "New task welcome", exact: true });
  const composer = page.locator("[data-vrcforge-composer-dropzone] textarea");
  await loading.waitFor();
  assert.equal(await loading.innerText(), "Loading selected conversation…", "cold selected conversation shows its pending status");
  assert.equal(await welcome.count(), 0, "cold existing chat does not show the new-task welcome title");
  await composer.fill("unsent draft survives transcript changes");
  assert.equal(await page.locator('[data-composer-primary-action="send"]').isDisabled(), true);

  await page.evaluate(() => window.setChatScenario("warm"));
  const warmMessage = page.locator('[data-chat-history-scroll] [data-conversation-item-id="warm-user"] [data-user-message-bubble]');
  await warmMessage.waitFor();
  assert.match(await warmMessage.innerText(), /Original cached conversation body/, "warm cached transcript renders its original message while authority is pending");
  assert.equal(await loading.count(), 0, "warm cached transcript does not show the cold loading skeleton");
  assert.equal(await composer.inputValue(), "unsent draft survives transcript changes", "draft survives rendering the cached transcript");
  assert.equal(await composer.isEditable(), true, "the local draft stays editable while the transcript is a read-only preview");
  const initialModelHistory = await page.evaluate(() => window.getModelHistory());

  await page.evaluate(() => window.setChatScenario("cancelled"));
  await welcome.waitFor({ timeout: 3000 });
  assert.equal(await page.locator('[data-conversation-item-id="cancelled"]').count(), 0);
  assert.equal(await composer.inputValue(), "unsent draft survives transcript changes");
  assert.deepEqual(await page.evaluate(() => window.getModelHistory()), []);

  await page.evaluate(() => window.setChatScenario("new"));
  await welcome.waitFor();
  assert.equal(await loading.count(), 0, "a genuinely empty new conversation has no transcript loading state");
  assert.equal(await composer.inputValue(), "unsent draft survives transcript changes", "draft survives returning to the empty new conversation");

  const newChatReminder = page.getByRole("dialog", { name: "这段对话已经很长" });
  const reminderState = ({ chatId = "older-chat", generation = "first", trigger = "auto", status = "applied",
    afterTokens = 51, contextLimit = 100, preview = false, selectedContextLimit } = {}) => page.evaluate(
    async ({ chatId, generation, trigger, status, afterTokens, contextLimit, preview, selectedContextLimit }) => {
      window.setChatScenario("ready");
      window.setReminderFixture({ chatId, preview, selectedContextLimit, compaction: { generation, status, trigger, afterTokens, contextLimit } });
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }, { chatId, generation, trigger, status, afterTokens, contextLimit, preview, selectedContextLimit },
  );
  for (const state of [{ afterTokens: 49 }, { afterTokens: 50 }, { afterTokens: null }, { contextLimit: null },
    { contextLimit: 0 }, { status: "compacting" }, { status: "failed", afterTokens: 85 }, { status: "cancelled" }, { preview: true }]) {
    await reminderState(state);
    assert.equal(await newChatReminder.count(), 0, `no suggestion for ${JSON.stringify(state)}`);
  }
  await reminderState();
  await newChatReminder.waitFor({ timeout: 4000 });
  assert.equal(await newChatReminder.count(), 1, "applied compaction above half the window shows one dialog");
  assert.equal(await newChatReminder.evaluate((node) => Boolean(node.closest("form, [data-chat-history-scroll]"))), false);
  assert.equal(await newChatReminder.getByRole("button").count(), 1, "the only action acknowledges the reminder");
  assert.deepEqual(await page.evaluate(() => window.getModelHistory()), initialModelHistory);
  assert.equal(await composer.inputValue(), "unsent draft survives transcript changes");

  await newChatReminder.getByRole("button", { name: "知道了", exact: true }).click();
  await newChatReminder.waitFor({ state: "detached" });
  assert.equal(await warmMessage.count(), 1, "acknowledgment keeps the selected conversation");
  await reminderState({ chatId: "another-chat", afterTokens: 23 });
  await reminderState();
  assert.equal(await newChatReminder.count(), 0, "returning to the same generation does not reopen the dialog");
  await page.reload();
  await loading.waitFor();
  await reminderState();
  assert.equal(await newChatReminder.count(), 0, "the acknowledgment survives a reload for the same generation");
  await reminderState({ generation: "second", afterTokens: 50 });
  assert.equal(await newChatReminder.count(), 0, "even a new generation at exactly half stays quiet");
  await reminderState({ generation: "third", trigger: "manual", afterTokens: 84 });
  await newChatReminder.waitFor();
  assert.equal(await composer.count(), 1, "a successful compaction below the automatic threshold leaves the chat writable");
  await page.keyboard.press("Escape");
  await newChatReminder.waitFor({ state: "detached" });

  const pressure = page.locator("[data-context-pressure]");
  await reminderState({ generation: "still-at-auto-line", afterTokens: 85 });
  await pressure.waitFor();
  assert.match(await pressure.innerText(), /85%/);
  assert.equal(await composer.count(), 1, "the composer remains available under pressure");
  assert.equal(await newChatReminder.count(), 0, "pressure uses a persistent status instead of the old modal");
  assert.equal(await pressure.evaluate(node => Boolean(node.closest("[data-chat-history-scroll], [data-user-message-bubble]"))), false);
  assert.deepEqual(await page.evaluate(() => window.getModelHistory()), initialModelHistory);
  assert.match(await warmMessage.innerText(), /Original cached conversation body/);
  for (const [name, counter] of [
    ["手动压缩", "manualCompactCount"],
    ["切换到更大窗口", "modelSettingsCount"],
    ["带当前人话交接开新会话", "handoffCount"],
  ]) {
    await pressure.getByRole("button", { name }).click();
    assert.equal(await page.evaluate(key => window[key], counter), 1);
  }
  await reminderState({ generation: "still-at-auto-line", afterTokens: 85, selectedContextLimit: 200 });
  assert.equal(await pressure.count(), 0, "a larger window clears the old warning");
  await reminderState({ generation: "at-send-line", afterTokens: 95 });
  await pressure.waitFor();
  assert.match(await pressure.innerText(), /95% 发送线/);

  const withdrawn = (id, sequence) => ({
    type: "user", id: "user-" + id, clientTurnId: id, text: id, queuedFrom: true, composerQueued: true,
    queueStatus: "cancelled", queueEnvelope: { queueId: "queue-" + id, sessionId: "original", sequence },
    attachments: [{ id: "file-" + id, name: id + ".txt", type: "text/plain", size: 1, payloadKind: "text", text: id }],
  });
  const incident = [
    withdrawn("second", 2),
    { id: "user-original", type: "user", text: "stopped input", clientTurnId: "original" },
    withdrawn("first", 1),
    { id: "stopped", type: "agent", response: { clientTurnId: "original", status: "cancelled", plan: { nextStep: "cancelled" } } },
  ];
  await composer.fill("existing");
  await page.evaluate(items => window.replaceStoppedItems(items), incident);
  await page.locator("[data-chat-unsent-drafts]").waitFor();
  assert.equal(await composer.inputValue(), "existing");
  const previews = page.locator("[data-chat-pending-turn-preview]");
  assert.deepEqual(await previews.allInnerTexts(), ["first", "second"]);
  assert.equal(await page.locator("[data-chat-resume-followups], [data-chat-pending-turn-steer]").count(), 0);
  assert.equal(await page.locator("[data-user-message-bubble], [data-agent-turn-cancelled]").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.getModelHistory()), []);
  await page.locator('[data-chat-pending-turn-edit="first"]').click();
  assert.equal(await composer.inputValue(), "first");
  assert.deepEqual(await previews.allInnerTexts(), ["existing", "second"]);
  await composer.fill("edited");
  await page.reload();
  await loading.waitFor();
  await page.evaluate(() => window.replaceStoppedItems([]));
  await welcome.waitFor();
  assert.equal(await composer.inputValue(), "edited");
  assert.deepEqual(await previews.allInnerTexts(), ["existing", "second"]);
  assert.deepEqual(await page.evaluate(() => window.sent), []);
  await composer.press("Enter");
  await page.waitForFunction(() => window.sent.length === 1);
  await composer.fill("later");
  await page.locator('[data-chat-pending-turn-edit="second"]').click();
  assert.equal(await composer.inputValue(), "second");
  await page.locator('[data-composer-primary-action="send"]').click();
  await page.waitForFunction(() => window.sent.length === 2);
  const sent = await page.evaluate(() => window.sent);
  assert.deepEqual(sent.map(({ id, ...body }) => body), [
    { text: "edited", attachments: ["first.txt"], sessionId: "original", history: [] },
    { text: "second", attachments: ["second.txt"], sessionId: "original", history: [] },
  ]);
  assert.notEqual(sent[0].id, sent[1].id);
  assert.notEqual(sent[0].id, "first");
  assert.deepEqual(await previews.allInnerTexts(), ["later", "existing"]);
  const removeDraft = page.locator("[data-chat-pending-turn-remove]");
  await removeDraft.last().click();
  assert.deepEqual(await previews.allInnerTexts(), ["later"]);
  await removeDraft.click();
  assert.equal(await previews.count(), 0);
  await page.evaluate(items => window.replaceStoppedItems(items), [withdrawn("single", 3)]);
  await page.waitForFunction(() => window.readDraft().input === "single");
  assert.equal(await composer.inputValue(), "single");
  assert.equal(await page.evaluate(() => window.sent.length), 2);
  await page.evaluate(() => localStorage.setItem("vrcforge_composer_draft:chat:owner:unsent", "{"));
  await page.reload();
  await loading.waitFor();
  assert.equal(await composer.inputValue(), "single", "unreadable optional draft state does not erase typed text");

  const evidenceDirectory = process.env.VRCFORGE_CHAT_CACHE_EVIDENCE_DIR;
  if (evidenceDirectory) {
    const screenshotPath = resolve(evidenceDirectory, "loading-ui.png");
    mkdirSync(dirname(screenshotPath), { recursive: true });
    await page.screenshot({ path: screenshotPath, fullPage: true });
  }
  assert.deepEqual(errors, [], "real ChatWorkspace renders without browser errors");
  console.log("PASS transcript loading, compaction, independent withdrawn drafts and same-session manual resubmission");
} finally {
  await browser?.close();
  server.closeAllConnections();
  await new Promise((resolveClose) => server.close(resolveClose));
}
