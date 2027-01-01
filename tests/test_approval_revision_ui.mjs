import assert from "node:assert/strict";
import { build } from "esbuild";
import { createRequire } from "node:module";
import { chromium } from "playwright";

// Keep both real change editors, the execution hook, API client and conversation history.
const fixture = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { useApprovalExecution } from "./src/features/approvals/use-approval-execution";
    import { ScopedPendingApprovalCard } from "./src/components/approvals/scoped-pending-approval-card";
    import { InlineApprovalCard } from "./src/components/chat/conversation-timeline";
    import { ConversationCard } from "./src/components/chat/conversation-card";
    import { buildChatHistory } from "./src/lib/conversation-utils";
    import { initializeI18n, setLocale } from "./src/i18n";
    const i18n = await initializeI18n();
    await setLocale("en-US");
    window.language = setLocale;
    const noop = async () => {};
    const owners = new Map([["session-a", "owner"], ["session-b", "continued"]]);
    function Fixture() {
      const [approval, setApproval] = useState(null);
      const [notice, setRuntimeNotice] = useState("");
      const [error, setError] = useState("");
      const [receipts, append] = useState([]);
      const items = approval ? [approval] : [];
      const execution = useApprovalExecution({
        endpoint: location.origin, activeRuntimeProjectPath: "E:/Unrelated", checkpointsVisible: false,
        pendingApprovalItems: items, externalApprovalItems: [], setError, setRuntimeNotice,
        appendToChat: (chat, item) => append(rows => [...rows, {chat, item}]),
        chatIdForSessionId: id => owners.get(id) || "",
        refresh: noop, refreshRuntimeRuns: noop, loadCheckpoints: noop, reloadChatStorageState: noop,
      });
      window.present = setApproval;
      window.revise = () => execution.modifyApprovalInComposer(approval, "update");
      window.receipts = receipts;
      window.historyForModel = () => buildChatHistory([
        { type: "user", id: "prior", text: "original instruction" },
        ...receipts.filter(row => row.chat === "owner").map(row => row.item),
      ], i18n.t.bind(i18n));
      const pending = items.filter(execution.awaitingDecision);
      return <>
        <output id="error">{error}</output><output id="notice">{notice}</output>
        <section id="chat">
          <ScopedPendingApprovalCard key={approval?.id} approvals={pending} actions={execution.approvalActions}
            onApprove={execution.approveShell} onReject={execution.rejectShell} onModifyApproval={execution.modifyApprovalInComposer} />
        </section>
        <section id="inline">{pending.map(item => <InlineApprovalCard key={item.id} approval={item}
          action={execution.approvalActions[item.id]} onModify={execution.modifyApprovalInComposer} />)}</section>
        {receipts.filter(row => row.item.type === "approval_revision").map(({item}) =>
          <ConversationCard key={item.id} item={item} />)}
      </>;
    }
    createRoot(document.querySelector("#root")).render(<Fixture />);
  ` },
  bundle: true, write: false, platform: "browser", format: "esm", jsx: "automatic", target: "es2022",
});
const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => { errors.push(error.message); console.error(error); });
  const calls = [];
  let response;
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.href === "https://approval.test/") return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    calls.push([request.method(), url.pathname, request.postDataJSON()]);
    return route.fulfill({ json: response });
  });
  await page.goto("https://approval.test/");
  await page.addScriptTag({ type: "module", content: fixture.outputFiles[0].text });
  await page.waitForFunction(() => !!window.present);
  const chat = page.locator("#chat"), inline = page.locator("#inline");
  const decision = name => chat.getByRole("button", { name, exact: true });
  const modify = page.getByRole("button", { name: "Modify", exact: true });
  const receipts = () => page.evaluate(() => window.receipts);
  const project = "E:/Original";
  const scope = { expectedProjectRoot: project, globalOnly: false };
  const base = { status: "pending", targetTool: "change_material", projectRoot: " " + project + " ",
    taskContext: { sessionId: "session-a" }, arguments: { raw: "PRIVATE" }, paramsSummary: { path: "PRIVATE" },
    preview: { command: "PRIVATE" }, allowFutureEligible: true };
  async function present(id, extra = {}) {
    await page.evaluate(item => window.present(item), { ...base, id, ...extra });
    await chat.locator('[data-approval-id="' + id + '"]').waitFor();
  }
  await present("goal", { goalDeliveryId: "delivery" });
  assert.equal(await modify.count(), 0);
  await page.evaluate(() => window.revise());
  await present("spent", { taskContext: { ...base.taskContext, approvalRevisionUsed: true } });
  assert.equal(await modify.count(), 0);
  assert.deepEqual(calls, []);
  await present("revision/first");
  assert.equal(await modify.count(), 2, "chat and inline cards both offer changes");
  await decision("Modify").click();
  const editor = chat.locator("[data-approval-revision-editor]");
  await editor.getByRole("textbox").fill("  ");
  assert.ok(await editor.getByRole("button", { name: "Request changes" }).isDisabled());
  await editor.getByRole("button", { name: "Cancel" }).click();
  assert.deepEqual(calls, []);
  const continuation = { ok: true, turnId: "next", session_id: "session-b", plan: { nextStep: "done", reply: "Resumed" } };
  response = { ok: false, message: "Revision not recorded", continuation };
  await inline.getByRole("button", { name: "Modify" }).click();
  await inline.getByRole("textbox").fill("different slot");
  await inline.getByRole("button", { name: "Request changes" }).click();
  await page.locator("#error").getByText(response.message).waitFor();
  assert.deepEqual(await receipts(), [], "failed revision cannot append a continuation");
  const requestedAt = "2026-03-02T12:30:00Z";
  response = { ok: true, approval: { ...base, revisionRequestedAt: requestedAt }, continuation };
  await decision("Modify").click();
  await editor.getByRole("combobox").click();
  await page.getByRole("option", { name: "Wrong target" }).click();
  await editor.getByRole("textbox").fill("  use the second slot  ");
  await editor.getByRole("button", { name: "Request changes" }).click();
  const receipt = page.locator("[data-approval-revision]");
  await receipt.getByText("Revision attempt in progress.").waitFor();
  assert.match(await receipt.innerText(), /use the second slot/);
  const path = "/api/app/agent/approvals/";
  const note = "Revise approval revision/first: change_material";
  assert.deepEqual(calls, [
    ["POST", path + "revision%2Ffirst/revision", { ...scope, reason: "different slot", denyReasonCode: "other", note }],
    ["POST", path + "revision%2Ffirst/revision", { ...scope, reason: "use the second slot", denyReasonCode: "wrong_target", note }],
  ]);
  const rows = await receipts();
  assert.deepEqual(rows.map(({ chat, item }) => [chat, item.type]), [["owner", "approval_revision"], ["continued", "agent"]]);
  const { id, ...saved } = rows[0].item;
  assert.deepEqual(saved, { type: "approval_revision", approvalId: "revision/first", targetTool: base.targetTool,
    status: "retrying", reason: "use the second slot", note, denyReasonCode: "wrong_target", requestedAt, createdAt: requestedAt });
  const history = await page.evaluate(() => window.historyForModel());
  assert.deepEqual(history.map(item => item.text), ["original instruction"]);
  assert.equal(await modify.count(), 0, "an accepted revision cannot reopen from a stale pending row");

  await present("approve");
  response = { ok: true, execution: { status: "needs_user_action", outcome: { summary: "Still waiting" } },
    continuation: { ...continuation, session_id: undefined, sessionId: "session-b" } };
  await decision("Allow once").click();
  await page.waitForFunction(() => window.receipts.length === 4);
  assert.deepEqual((await receipts()).slice(-2).map(({ chat, item }) => [chat, item.type, item.error]),
    [["owner", "result", "Still waiting"], ["continued", "agent", undefined]]);
  assert.deepEqual(calls.at(-1), ["POST", path + "approve/approve", scope]);
  await present("future", { projectRoot: "" });
  response = { ok: true, execution: { status: "awaiting_approval", outcome: { summary: "Pending review" } } };
  await decision("Always allow this category").click();
  await page.getByRole("menuitem").click();
  await page.waitForFunction(() => window.receipts.length === 5);
  assert.equal((await receipts()).at(-1).item.error, "Pending review");
  assert.deepEqual(calls.at(-1), ["POST", path + "future/approve", { globalOnly: true, allowFutureCategory: true }]);

  await present("reject");
  response = { ok: false, message: "Rejection failed", continuation };
  await decision("Reject").click();
  await page.locator("#error").getByText(response.message).waitFor();
  assert.equal((await receipts()).length, 5);
  response = { ok: true, continuation };
  await decision("Reject").click();
  await page.waitForFunction(() => window.receipts.length === 7);
  assert.deepEqual((await receipts()).slice(-2).map(({ chat, item }) => [chat, item.type]), [["owner", "result"], ["continued", "agent"]]);
  assert.deepEqual(calls.slice(-2), Array(2).fill(["POST", path + "reject/reject", scope]));

  await present("orphan", { taskContext: { sessionId: "missing" } });
  const previous = calls.length;
  const require = createRequire(import.meta.url);
  for (const language of ["en-US", "zh-CN", "ja-JP", "zh-TW"]) {
    const label = require("../src/locales/" + language + ".json").chat.linkTargetMissing;
    await page.evaluate(code => window.language(code), language);
    await page.evaluate(() => window.revise());
    await page.locator("#notice").getByText(label, { exact: true }).waitFor();
  }
  assert.equal(calls.length, previous);
  await page.evaluate(() => window.language("en-US"));
  response = { ok: true, execution: { error: "Missing owner" }, continuation: { ...continuation, session_id: "missing" } };
  await decision("Allow once").click();
  await decision("Allow once").waitFor({ state: "detached" });
  assert.equal((await receipts()).length, 7, "never route an unknown owner to the current chat");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
