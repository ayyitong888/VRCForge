import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright";

const replayPath = process.env.VRCFORGE_APPROVAL_RECEIPT_REPLAY;
const savedReceipt = replayPath ? JSON.parse(readFileSync(replayPath, "utf8")) : {
  id: "rollback-approval",
  projectRoot: "D:/TestProject",
  status: "applied",
  targetTool: "vrcforge_restore_checkpoint",
};
const receipt = Array.isArray(savedReceipt) ? savedReceipt[0] : savedReceipt;
assert.ok(receipt.id && receipt.projectRoot && receipt.status === "applied");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { initializeI18n, setLocale } from "./src/i18n";
    import { useApprovalExecution } from "./src/features/approvals/use-approval-execution";
    import { runtimePendingItems } from "./src/features/runtime/runtime-pending-items";
    import { countTaskbarAttention } from "./src/lib/taskbar-attention";
    function Fixture() {
      const [error, setError] = useState("");
      const [notice, setRuntimeNotice] = useState("");
      const approval = window.approval;
      const [project, setProject] = useState(approval.projectRoot || "");
      window.switchProject = () => setProject("D:/Other");


      const [isPending, setPending] = useState(true);
      window.setPending = setPending;
      const rows = isPending && project === (approval.projectRoot || "") ? [{ ...approval, status: "pending" }] : [];
      const execution = useApprovalExecution({
        endpoint: "http://127.0.0.1:8757",
        activeRuntimeProjectPath: project,
        checkpointsVisible: false,
        pendingApprovalItems: rows,
        externalApprovalItems: window.mockExternal ? [approval] : [],
        setRuntimeNotice, setError,
        appendToChat: (id, item) => window.items.push([id, item.type, item.error]), chatIdForSessionId: () => "chat",
        refresh: async () => {
          window.refreshes.push("workspace");
          if (window.refreshFailure) throw new Error("snapshot unavailable");
        },
        refreshRuntimeRuns: async () => { window.refreshes.push("runtime"); },
        loadCheckpoints: async () => { window.refreshes.push("checkpoints"); },
        reloadChatStorageState: async () => { window.refreshes.push("history"); return true; },
      });
      const pending = rows.filter(execution.awaitingDecision);
      const items = runtimePendingItems({ t: key => key, approvals: pending, questions: [], runtimeReviews: [],
        approvalOwner: () => ({id: "chat", title: "Conversation"}) });
      const badge = countTaskbarAttention({ chats: [], approvals: pending, pendingQuestionIds: new Set() });
      window.decide = action => action === "revision" ? execution.modifyApprovalInComposer(rows[0], "adjust the curve")
        : action === "reject" ? execution.rejectShell(approval.id) : execution.approveShell(approval.id);
      return <>
        <output id="inbox" data-pending={isPending}>{items.length + "/" + badge}</output>
        <button data-project={project} disabled={Boolean(execution.approvalActions[approval.id])}
          onClick={() => execution.approveShell(approval.id)}>批准</button>
        <output id="error">{error}</output>
        <output id="notice">{notice}</output>
      </>;
    }
    async function mount() {
      await initializeI18n();
      await setLocale("zh-CN");
      createRoot(document.getElementById("root")).render(<Fixture />);
    }
    void mount();
  ` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
});

const browser = await chromium.launch({
  headless: true,
  channel: process.env.VRCFORGE_BROWSER_CHANNEL || (process.platform === "win32" ? "msedge" : undefined),
});
try {
  for (const action of ["approve", "reject", "revision"]) {
    const page = await browser.newPage();
    await page.setContent('<div id="root"></div>');
    await page.evaluate(approval => {
      window.approval = { ...approval, taskContext: { sessionId: "owner" } };
      window.refreshes = []; window.items = []; window.decisions = [];
      window.__TAURI_INTERNALS__ = { invoke(command) {
        if (command === "fetch_agent_approvals") return Promise.resolve({ ok: true, approvals: [{ ...window.approval, status: "pending" }] });
        window.decisions.push(command);
        return new Promise(resolve => { window.respond = ok => resolve({ ok }); });
      } };
    }, receipt);
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    const inbox = page.locator("#inbox");
    await inbox.waitFor();
    const snapshot = async value => {
      await page.evaluate(next => window.setPending(next), value);
      await page.locator('#inbox[data-pending="' + value + '"]').waitFor();
    };
    assert.equal(await inbox.textContent(), "1/1");
    for (const accepted of [false, true]) {
      await page.evaluate(({ action, accepted }) => {
        window.refreshFailure = accepted;
        void window.decide(action);
        void window.decide(action);
      }, { action, accepted });
      await page.locator("button:disabled").waitFor();
      assert.equal(await inbox.textContent(), "0/0", action + ": sidebar and taskbar retire before POST returns");
      await page.evaluate(ok => window.respond(ok), accepted);
      await page.locator("button:enabled").waitFor();
      assert.equal(await inbox.textContent(), accepted ? "0/0" : "1/1",
        action + ": only an unaccepted decision may become pending again after refresh failure");
    }
    await snapshot(false);
    await snapshot(true);
    assert.equal(await inbox.textContent(), "0/0", "a late pending snapshot cannot reopen a settled decision");
    await page.evaluate(action => { void window.decide(action); }, action);
    assert.equal(await page.evaluate(() => window.decisions.length), 2, "accepted IDs cannot be resubmitted from stale rows");
    await page.close();
  }
  const switched = await browser.newPage();
  const requests = [];
  let loseReply;
  const blocked = new Promise(resolve => { loseReply = resolve; });
  await switched.route("**/*", async route => {
    const req = route.request();
    if (req.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const url = new URL(req.url());
    requests.push([req.method(), url.pathname, req.postDataJSON() ?? Object.fromEntries(url.searchParams)]);
    if (req.method() === "POST") {
      await blocked;
      return route.abort();
    }
    return route.fulfill({ json: { ok: true, approvals: [receipt] } });
  });
  await switched.goto("http://127.0.0.1:8757/");
  await switched.evaluate(value => { window.approval = value; window.refreshes = []; }, receipt);
  await switched.addScriptTag({ content: bundle.outputFiles[0].text });
  await switched.getByRole("button").evaluate(button => { button.click(); button.click(); });
  await switched.evaluate(() => window.switchProject());
  await switched.locator('button[data-project="D:/Other"]').waitFor();
  loseReply();
  await switched.locator("button:enabled").waitFor();
  assert.deepEqual(requests, [
    ["POST", "/api/app/agent/approvals/" + encodeURIComponent(receipt.id) + "/approve",
      { expectedProjectRoot: receipt.projectRoot, globalOnly: false }],
    ["GET", "/api/app/agent/approvals", { projectRoot: receipt.projectRoot }],
  ]);
  assert.deepEqual(await switched.evaluate(() => [window.refreshes, document.querySelector("#notice").textContent,
    document.querySelector("#error").textContent]), [[], "", ""], "late A receipt must not refresh or notify B");
  await switched.close();

  for (const mode of ["partial", "wrong-project", "repair", "applied", "pending", "other-approval", "lookup-unavailable", "global", "external", "checkpoint-undo", "checkpoint-undo-no-backup", "checkpoint-undo-offline"]) {
    const submitted = mode === "global" || mode === "external"
      ? { ...receipt, projectRoot: undefined }
      : mode === "repair" ? { ...receipt, targetTool: "vrcforge_repair_project_chat_store" }
      : mode === "partial" ? { ...receipt, targetTool: "apply", taskContext: { sessionId: "owner" } }
      : mode.startsWith("checkpoint-undo") ? { ...receipt, targetTool: "vrcforge_restore_checkpoint",
        arguments: { checkpointId: "saved", restoreMode: "operation" },
        preview: { checkpoint: { id: "saved", restoreMode: "operation" } } }
      : receipt;
    const page = await browser.newPage();
    await page.goto("about:blank");
    await page.setContent('<div id="root"></div>');
    await page.evaluate(({ mode, receipt }) => {
      window.approval = receipt;
      window.mockExternal = mode === "external";
      window.refreshes = [];
      window.calls = [];
      window.items = [];
      Object.defineProperty(window, "__TAURI_INTERNALS__", { value: {
        invoke(command, args) {
          window.calls.push({ command, request: args.request });
          if (command === "approve_agent_approval") {
            if (mode === "partial") return Promise.resolve({
              ok: true, execution: {
                status: "needs_user_action", outcome: { summary: "Recovered transaction, task still pending" },
                result: { resolvedApplyRecoveries: ["transaction"] },
              },
            });
            if (mode === "checkpoint-undo-offline") return Promise.resolve({ ok: true, execution: { status: "pending",
              result: { restored: false, diskRestored: true, diskVerified: true, unityReloadPending: true } } });
            if (mode.startsWith("checkpoint-undo")) return Promise.resolve({ ok: true, execution: { status: "executed",
              result: { restored: true, afterStateSkippedFiles: ["Assets/Unknown.cs"],
                ...(mode === "checkpoint-undo" ? { restoreSafetyCheckpointId: "safety-1" } : {}) } } });
            return Promise.reject(`Network Error: http://127.0.0.1:8757/api/app/agent/approvals/${receipt.id}/approve: os error 10060`);
          }
          if (mode === "lookup-unavailable") return Promise.reject("os error 10060");
          const actualReceipt = { ...receipt };
          if (mode === "wrong-project") actualReceipt.projectRoot = "D:/Other";
          if (mode === "pending") actualReceipt.status = "pending";
          if (mode === "other-approval") actualReceipt.id = "different-approval";
          return Promise.resolve({ ok: true, approvals: [actualReceipt] });
        },
      } });
    }, { mode, receipt: submitted });
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    await page.getByRole("button", { name: "批准" }).click();
    await page.locator("button:enabled").waitFor();
    const globalOnly = !submitted.projectRoot;
    const expectedCalls = [
      { command: "approve_agent_approval", request: { approvalId: submitted.id, expectedProjectRoot: submitted.projectRoot, globalOnly, timeoutMs: 180000 } },
    ];
    if (mode !== "external" && mode !== "partial" && !mode.startsWith("checkpoint-undo")) {
      expectedCalls.push({ command: "fetch_agent_approvals", request: { projectRoot: submitted.projectRoot, globalOnly, timeoutMs: 30000 } });
    }
    assert.deepEqual(await page.evaluate(() => window.calls), expectedCalls,
      "reconciliation uses a scoped read where available and only sends one approval operation");
    const refreshes = await page.evaluate(() => window.refreshes);
    assert.deepEqual(await page.evaluate(() => window.items), mode === "partial"
      ? [["chat", "result", "Recovered transaction, task still pending"]] : []);
    if (mode === "partial") {
      assert.deepEqual(refreshes, ["workspace", "runtime", "checkpoints"]);
      assert.equal(await page.locator("#notice").textContent(), "");
      assert.equal(await page.locator("#error").textContent(), "");
    } else if (mode === "checkpoint-undo-offline") {
      assert.equal(await page.locator("#notice").textContent(), "磁盘文件已按检查点恢复并核对。请启动 Unity 打开工程，待重载后再确认。");
    } else if (mode === "checkpoint-undo" || mode === "checkpoint-undo-no-backup") {
      const notice = await page.locator("#notice").textContent();
      assert.match(notice, /^已撤销这一步操作。/);
      assert.match(notice, /写入后状态无法确认，撤销时会保留：Assets\/Unknown\.cs。$/);
      assert.equal(notice.includes("如果撤错了，可以从检查点列表里的「恢复前自动备份」撤回来。"), mode === "checkpoint-undo",
        "undo-again text must only appear when the result names a real safety backup");
      assert.equal(await page.locator("#error").textContent(), "");
      assert.deepEqual(refreshes, ["workspace", "runtime", "checkpoints"]);
    } else if (mode === "applied" || mode === "global" || mode === "repair") {
      assert.equal(await page.locator("#notice").textContent(), "已核对审批记录，这项操作已执行。");
      assert.equal(await page.locator("#error").textContent(), "");
      assert.deepEqual(refreshes, ["workspace", "runtime", mode === "repair" ? "history" : "checkpoints"]);
    } else {
      assert.equal(await page.locator("#notice").textContent(), "");
      assert.equal(await page.locator("#error").textContent(), "暂时无法确认这项操作是否执行，请查看审批记录确认状态。");
      assert.deepEqual(refreshes, []);
    }
    await page.close();
  }
} finally {
  await browser.close();
}
console.log("Lost approval replies reconcile the exact receipt without repeating a write or exposing transport details.");
