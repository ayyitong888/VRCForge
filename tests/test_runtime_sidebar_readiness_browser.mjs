import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { build } from "esbuild";
import postcss from "postcss";
import tailwind from "tailwindcss";

const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { RightRuntimeSidebar } from "./src/features/runtime/runtime-sidebar";
    import { AgentQuestionCard } from "./src/components/chat/agent-question-card";
    import { useScopedUnityReadiness } from "./src/hooks/use-scoped-unity-readiness";
    import { pendingQuestionReviewTargets, filterQuestionsForRuntimeScope, runtimeReviewTargets, runtimeTurnItemForChat } from "./src/lib/runtime-scope";
    import { initializeI18n, setLocale } from "./src/i18n";
    const root = createRoot(document.getElementById("root"));
    const ready = initializeI18n();
    window.setStatusLocale = setLocale;
    window.showSidebar = async (state, pendingApprovals = 0, projectType = "unity", hasExternalPendingApprovals = false, reviewFixture, projectPath = "", developerOptionsEnabled = false) => {
      await ready;
      window.approvalsOpened = false;
      window.reviewItemOpened = undefined;
      const bridge = state === "offline" ? "warning" : state === "checking" ? "unknown" : "ok";
      const tools = state === "ready" ? "ok" : state === "checking" ? "unknown" : "warning";
      function Sidebar() {
        const [active, setActive] = useState(reviewFixture?.activeChatId || "");
        const [reveal, setReveal] = useState();
        const { chats = [], questions = [], runtimeAttention = [] } = reviewFixture || {};
        const review = pendingQuestionReviewTargets(chats, questions, active);
        const currentChat = chats.find((chat) => chat.id === active);
        const runtimeReviews = runtimeReviewTargets(chats, runtimeAttention, questions);
        const scoped = useScopedUnityReadiness(location.origin, projectPath, Boolean(projectPath));
        window.applyDoctorUnityReadiness = scoped.applyDoctorReadiness;
        return <><RightRuntimeSidebar
        runtimeConnected loadingUnityStatus={projectPath ? scoped.loading : state === "checking"} workspaceProjectLabel={projectPath || "VRCForge"} workspaceProjectPath={projectPath}
        workspaceProjectType={projectType} projectWorkspace
        selectedProjectComponent={{status:"ok"}} backendComponent={{status:"ok"}} mcpPackageComponent={{status:"ok"}}
        unityBridgeComponent={projectPath ? scoped.components.unityMcpBridgeReachable : {status:bridge}} unityInstanceComponent={projectPath ? scoped.components.unityMcpInstance : {status:bridge}}
        unityToolsComponent={projectPath ? scoped.components.vrcForgeUnityTools : {status:tools, message:state === "ready" ? "VRCForge Unity tools are ready." : undefined, detail:state === "checking" ? undefined : {readiness:{
          ready:state === "ready", blockerCode:state === "offline" ? "unity_core_connection_failed" : "unknown",
        }}}}
        authorizationStatus={{source:"none",status:"unknown"}} agentProgress={[]}
        subAgentTaskCount={0} subAgentRunningTaskCount={0} subAgentCompletedTaskCount={0}
        userAttachmentSources={[]} approvalsLoaded pendingApprovals={pendingApprovals} workspaceSummary={null}
        hasExternalPendingApprovals={hasExternalPendingApprovals}
        pendingItems={[...review.targets.map(({chat, question}) => ({id:question.questionId, kind:"question",
          title:question.question, chatTitle:chat.title || chat.id, onOpen: () => {
            setActive(chat.id);
            setReveal({questionId:question.questionId});
          }})), ...runtimeReviews.map(({chat, run, kind}) => ({id:run.turnId, chatTitle:chat.title || chat.id,
            kind:"runtimeReview", reviewKind:kind, onOpen: () => {
              setActive(chat.id);
              window.reviewItemOpened = runtimeTurnItemForChat(chat, run)?.id;
            }}))]}
        activeDesktopActions={[]} refreshUnityStatus={scoped.refresh} providerTestAttempted={false}
        developerOptionsEnabled={developerOptionsEnabled}
        onHideSidebar={() => {}} onOpenPendingApprovals={() => window.approvalsOpened = true}
        localizeHealthMessage={(message) => message || ""} />
        <output data-review-owner>{active}</output>
        {reveal && currentChat && <AgentQuestionCard
          questions={filterQuestionsForRuntimeScope(questions, {sessionId: currentChat.sessionId, projectRoot: currentChat.projectPath || ""})}
          reveal={reveal} onAnswerQuestion={() => { throw new Error("Navigation must not answer the question"); }} onDismissQuestion={() => {}} />}
        </>;
      }
      root.render(<Sidebar />);
    };
  ` },
  bundle: true, write: false, platform: "browser", format: "iife", jsx: "automatic",
});
const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const css = await postcss([tailwind("tailwind.config.ts")]).process("@tailwind base; @tailwind utilities;", { from: undefined });
const server = createServer((_, response) => {
  response.setHeader("Content-Type", "text/html; charset=utf-8");
  response.end('<main id="root"></main>');
});
let browser;
try {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  const page = await browser.newPage({ viewport: { width: 300, height: 600 } });
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
  await page.addStyleTag({ content: css.css });
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const show = (...args) => page.evaluate((sidebarArgs) => window.showSidebar(...sidebarArgs), args);
  await verifyDoctorReadback(page, show);
  await show("blocked", 1);
  const blocked = page.locator('[data-unity-readiness="blocked"]');
  await blocked.waitFor({ timeout: 4000 });
  assert.match(await blocked.innerText(), /Unity is connected.*Project tools are unavailable/);
  assert.match(await blocked.innerText(), /Switch to Unity and check whether the project is still loading or waiting for you to respond/);
  const blockedGeometry = await page.evaluate(() => {
    const notice = document.querySelector('[data-unity-readiness="blocked"]');
    const approval = document.querySelector('[data-vrcforge-status="approval"]');
    return {
      notice: notice.getBoundingClientRect().toJSON(),
      approval: approval.getBoundingClientRect().toJSON(),
      noticeScrollWidth: notice.scrollWidth,
      noticeClientWidth: notice.clientWidth,
    };
  });
  assert.ok(blockedGeometry.notice.bottom <= blockedGeometry.approval.top
    || blockedGeometry.approval.bottom <= blockedGeometry.notice.top,
    `the wrapped readiness notice must not overlap the adjacent approval row at 300px: ${JSON.stringify(blockedGeometry)}`);
  assert.ok(blockedGeometry.noticeScrollWidth <= blockedGeometry.noticeClientWidth,
    "readiness text must stay within the sidebar at 300px");
  assert.equal(await blocked.locator("details").evaluate((element) => element.open), false);
  const details = page.getByRole("button", { name: "Environment details" });
  assert.equal(await details.getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator("[data-vrcforge-project-environment]").isVisible(), false);
  const approval = page.locator('[data-vrcforge-status="approval"]');
  assert.match(await approval.innerText(), /Pending approvals.*1 operation awaiting approval/s);
  await approval.click();
  assert.equal(await page.evaluate(() => window.approvalsOpened), true);
  assert.equal(await details.getAttribute("aria-expanded"), "false");
  await show("ready", 0);
  await details.click();
  await page.locator('[data-vrcforge-project-environment] [data-vrcforge-status="unity"]').waitFor({ state: "visible", timeout: 4000 });
  for (const hiddenKey of ["core", "mcp-core", "mcp-bridge", "tools"]) {
    assert.equal(await page.locator(`[data-vrcforge-project-environment] [data-vrcforge-status="${hiddenKey}"]`).count(), 0);
  }
  await show("ready", 0, "unity", false, undefined, "", true);
  await details.click();
  const toolsStatus = page.locator('[data-vrcforge-project-environment] [data-vrcforge-status="tools"]');
  await toolsStatus.waitFor({ state: "visible", timeout: 4000 });
  assert.equal(await toolsStatus.locator(".bg-success").count(), 1);
  assert.equal(await page.locator("[data-unity-readiness]").count(), 0);
  assert.match(await toolsStatus.innerText(), /Unity tools are ready/);
  assert.equal(await approval.count(), 0);
  await show("offline", 0);
  const unavailable = page.locator('[data-unity-readiness="unavailable"]');
  await unavailable.waitFor();
  assert.match(await unavailable.innerText(), /Not connected to Unity yet/);
  await show("checking", 0);
  await page.locator('[data-unity-readiness="checking"]').waitFor();
  const checking = page.locator('[data-unity-readiness="checking"]');
  assert.match(await checking.innerText(), /Checking the Unity connection/);
  assert.ok(await checking.evaluate((element) => element.scrollWidth <= element.clientWidth),
    "the checking message must stay within the sidebar at 300px");
  assert.equal(await page.getByRole("alert").count(), 0);
  await show("ready", 1, "general", true);
  await approval.click();
  assert.equal(await page.evaluate(() => window.approvalsOpened), true);
  await show("ready", 1, "general", false);
  await approval.click();
  assert.equal(await page.evaluate(() => window.approvalsOpened), true, "internal general-project approvals remain available in the sidebar");
  const fixture = process.env.VRCFORGE_REVIEW_REPLAY
    ? JSON.parse(readFileSync(process.env.VRCFORGE_REVIEW_REPLAY, "utf8"))
    : {
      activeChatId: "unity",
      chats: [
        { id: "unity", sessionId: "unity-session", projectPath: "D:/Fixture", items: [{ type: "question_answer", questionId: "answered" }] },
        { id: "other", sessionId: "other-session", projectPath: "", items: [] },
      ],
      questions: [
        { questionId: "answered", sessionId: "unity-session", projectRoot: "D:/Fixture", status: "pending", needsUserAction: true },
        { questionId: "pending", sessionId: "other-session", status: "pending", needsUserAction: true, question: "Which view should we look at first?", options: [{ id: "face", label: "Face" }] },
      ],
    };
  const pending = fixture.questions.at(-1);
  const owner = fixture.chats.find((chat) => chat.sessionId === pending.sessionId);
  await show("ready", 0, "unity", false, fixture);
  const questionRow = page.locator('[data-vrcforge-status="runtime-question"]');
  const review = page.getByRole("button", { name: /Task needs review/ });
  await questionRow.waitFor({ timeout: 3000 });
  assert.ok((await questionRow.innerText()).includes(pending.question));
  assert.match(await questionRow.innerText(), /Agent question/);
  assert.equal(await review.count(), 0);
  assert.equal(await approval.count(), 0);
  await page.evaluate(() => window.setStatusLocale("zh-CN"));
  const localizedQuestion = questionRow.filter({ hasText: "智能体提问" });
  await localizedQuestion.waitFor();
  assert.ok((await localizedQuestion.innerText()).includes(pending.question));
  await page.evaluate(() => window.setStatusLocale("en-US"));
  await questionRow.click();
  const card = page.locator("[data-chat-question-dock]");
  await card.waitFor();
  assert.equal(await page.locator("[data-review-owner]").textContent(), owner.id);
  assert.ok((await card.innerText()).includes(pending.question));
  assert.ok((await card.innerText()).includes(pending.options[0].label));

  if (!process.env.VRCFORGE_REVIEW_REPLAY) {
    await show("ready", 0, "unity", false, {
      activeChatId: "alias",
      chats: [
        { ...owner, id: "alias" },
        { ...owner, items: [{ type: "user", clientTurnId: "question-origin" }] },
      ],
      questions: [{ ...pending, originClientTurnId: "question-origin" }],
    });
    await page.locator("[data-review-owner]").getByText("alias").waitFor();
    await questionRow.click();
    assert.equal(await page.locator("[data-review-owner]").textContent(), owner.id);
  }

  const blockedRun = { sessionId: "review-session", clientTurnId: "review-client", turnId: "review-turn", status: "blocked" };
  const blockedReply = {
    id: "blocked-reply", type: "agent",
    response: { clientTurnId: blockedRun.clientTurnId, turnId: blockedRun.turnId,
      plan: { completionGate: { reason: "question_pending", status: "needs_user_action" } } },
  };
  const answered = { type: "question_answer", questionId: "previously-answered" };
  const stale = {
    activeChatId: "review-chat",
    chats: [{ id: "review-chat", sessionId: blockedRun.sessionId, projectPath: "D:/Fixture", items: [blockedReply, answered] }],
    questions: [{ questionId: answered.questionId, sessionId: blockedRun.sessionId, projectRoot: "D:/Fixture", status: "answered" }],
    runtimeAttention: [blockedRun],
  };
  await show("ready", 0, "unity", false, stale);
  await page.locator('[data-review-owner]').getByText("review-chat").waitFor();
  assert.equal(await questionRow.count(), 0, "answered questions clear the question row");
  assert.equal(await review.count(), 0, "a blocked origin must not show a review badge after its question is answered");

  delete blockedReply.response.plan.completionGate;
  stale.questions[0].originClientTurnId = blockedRun.clientTurnId;
  await show("ready", 0, "unity", false, stale);
  assert.equal(await review.count(), 0, "an answered Question owns its old continuation receipt even without a gate");

  stale.questions[0].originClientTurnId = "another-client";
  await show("ready", 0, "unity", false, stale);
  await review.waitFor();

  const viewedTimeout = {
    ...blockedRun, turnId: "viewed-timeout", reason: "tool_poll_timeout", completionReason: "tool_poll_timeout",
    updatedAt: "2026-11-01T10:30:00Z",
  };
  await show("ready", 0, "unity", false, {
    activeChatId: "catalog-only",
    chats: [{ id: "catalog-only", sessionId: viewedTimeout.sessionId, items: [], lastViewedAt: viewedTimeout.turnId }],
    runtimeAttention: [viewedTimeout],
  });
  await page.locator('[data-review-owner]').getByText("catalog-only").waitFor();
  assert.equal(await review.count(), 0, "a catalog-only chat respects the persisted receipt ID");
  for (const [lastViewedAt, expectedCount] of [[`runtime-reply-${viewedTimeout.clientTurnId}`, 0], ["2099-01-01T00:00:00Z", 1]]) {
    await show("ready", 0, "unity", false, {
      activeChatId: "catalog-only",
      chats: [{ id: "catalog-only", sessionId: viewedTimeout.sessionId, items: [], lastViewedAt }],
      runtimeAttention: [viewedTimeout],
    });
    await page.locator('[data-review-owner]').getByText("catalog-only").waitFor();
    assert.equal(await review.count(), expectedCount, "the persisted reply ID, not a notification date, determines the review badge");
  }

  blockedReply.response.plan.completionGate = { reason: "verification_required" };
  stale.chats[0].lastViewedAt = blockedReply.id;
  await show("ready", 0, "unity", false, stale);
  await page.getByRole("button", { name: /Task check needs action/ }).click();
  assert.equal(await page.evaluate(() => window.reviewItemOpened), blockedReply.id);

  blockedReply.response.plan.completionGate.reason = "verification_failed";
  const combined = { ...stale, activeChatId: owner.id, chats: [...stale.chats, owner], questions: [...stale.questions, pending] };
  await show("ready", 1, "unity", false, combined);
  await questionRow.waitFor();
  await approval.waitFor();
  const pendingList = page.locator("[data-runtime-pending-list]");
  const verification = pendingList.getByRole("button", { name: /Task check did not pass/ });
  assert.match(await verification.innerText(), /review-chat/);
  await verification.click();
  assert.equal(await page.evaluate(() => window.reviewItemOpened), blockedReply.id);
  assert.equal(await page.locator("[data-review-owner]").textContent(), "review-chat");

  blockedReply.response.plan.completionGate.reason = "question_pending";
  blockedReply.response.steps = [{ tool: "vrcforge_request_project_selection", result: { projectSelectionRequested: true } }];
  await show("ready", 0, "unity", false, stale);
  await page.getByRole("button", { name: /Project selection required/ }).click();
  assert.equal(await page.evaluate(() => window.reviewItemOpened), blockedReply.id);

  delete blockedReply.response.clientTurnId;
  delete blockedReply.response.turnId;
  stale.runtimeAttention = [{ sessionId: blockedRun.sessionId, status: "blocked" }];
  await show("ready", 0, "unity", false, stale);
  await review.waitFor({ state: "detached" });
  if (process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY) {
    const { run, terminal, question } = JSON.parse(readFileSync(process.env.VRCFORGE_QUESTION_CONTINUATION_REPLAY, "utf8"));
    assert.equal(question.status, "answered");
    await show("ready", 0, "unity", false, {
      activeChatId: "original",
      chats: [{ id: "original", sessionId: run.sessionId, projectPath: run.projectRoot, items: [
        { id: "original-reply", type: "agent", response: terminal },
        { id: "original-answer", type: "question_answer", questionId: question.questionId },
      ] }],
      questions: [question],
      runtimeAttention: [run],
    });
    await page.locator("[data-review-owner]").getByText("original").waitFor();
    assert.equal(await review.count(), 0, "the original answered Milltina question cannot keep the review badge active");
  }
  await page.evaluate(() => {
    window.unityRequests = [];
    window.__TAURI_INTERNALS__ = { invoke: (command, { request }) => new Promise((resolve, reject) => {
      window.unityRequests.push({ command, path: request.projectPath, resolve, reject });
    }) };
    window.resolveUnityRequest = (index, ready, resultProjectPath = window.unityRequests[index].path) => {
      window.unityRequests[index].resolve({ ok: true, projectPath: resultProjectPath, components: {
        unityMcpBridgeReachable: { status: ready ? "ok" : "warning" },
        vrcForgeUnityTools: { status: ready ? "ok" : "warning", detail: { readiness: {
          ready, blockerCode: ready ? "" : "unity_core_package_incomplete",
        } } },
      } });
    };
  });
  const firstProject = "E:/fixture/projects/internal test";
  const secondProject = "D:/fixture/projects/internal test";
  await show("offline", 0, "unity", false, null, firstProject);
  await page.waitForFunction(() => window.unityRequests.length === 1);
  await page.locator('[data-unity-readiness="checking"]').waitFor();
  await page.evaluate(() => window.resolveUnityRequest(0, true));
  await page.locator("[data-unity-readiness]").waitFor({ state: "detached" });
  await page.getByRole("button", {name: "Refresh Unity tools"}).click({ timeout: 3000 });
  await page.waitForFunction(() => window.unityRequests.length === 2);

  await show("ready", 0, "unity", false, null, secondProject);
  await page.waitForFunction(() => window.unityRequests.length === 3);
  await page.evaluate(() => window.resolveUnityRequest(2, false));
  await unavailable.getByText(/Core is missing or incomplete/i).waitFor({ timeout: 3000 });
  await page.evaluate(() => window.resolveUnityRequest(1, true));
  assert.equal(await unavailable.count(), 1, "a late ready response for the first project must not clear the second project's blocker");
  assert.deepEqual(await page.evaluate(() => window.unityRequests.map(({command, path}) => [command, path])), [
    ["refresh_unity_readiness", firstProject], ["refresh_unity_readiness", firstProject], ["refresh_unity_readiness", secondProject],
  ]);
  await show("ready");
  await page.locator("[data-unity-readiness]").waitFor({ state: "detached" });
  assert.equal(await page.evaluate(() => window.unityRequests.length), 3, "an unbound session uses the supplied global health");
  console.log("Unity readiness, approval access and pending review navigation passed");
} finally {
  await browser?.close();
  await new Promise((resolve) => server.close(resolve));
}

async function verifyDoctorReadback(page, show) {
  const projectPath = "D:/fixture/projects/Avatar";
  const snapshot = (ready) => ({
    projectPath, components: {
      unityMcpInstance: { status: ready ? "ok" : "warning" },
      unityMcpBridgeReachable: { status: ready ? "ok" : "warning" },
      vrcForgeUnityTools: { status: ready ? "ok" : "warning", detail: { readiness: { ready } } },
    },
  });
  await page.evaluate(() => {
    window.receipts = [];
    window.__TAURI_INTERNALS__ = { invoke: async (command, { request }) => {
      if (command === "acknowledge_doctor_sidebar") return window.receipts.push(request.body);
      if (command === "refresh_unity_readiness") return new Promise(resolve => { window.resolvePoll = resolve; });
      throw new Error(command);
    } };
  });
  await show("offline", 0, "unity", false, null, projectPath);
  await page.waitForFunction(() => Boolean(window.resolvePoll));
  const report = (data) => page.evaluate(payload => window.applyDoctorUnityReadiness(payload), data);
  const details = page.getByRole("button", { name: "Environment details" });
  const row = page.locator('[data-vrcforge-status="unity"]');
  const notice = page.locator('[data-unity-readiness="unavailable"]');
  await report(snapshot(false)); // Manual Doctor read. The previous poll is still pending.
  await notice.waitFor({ timeout: 3000 });
  await report({ ...snapshot(true), requestId: "a".repeat(32) });
  assert.equal(await details.getAttribute("aria-expanded"), "false");
  assert.equal(await notice.count(), 0);
  assert.equal(await row.isVisible(), false);
  const [collapsed] = await page.evaluate(() => window.receipts);
  assert.equal(collapsed.panel, "collapsed");
  assert.equal(collapsed.previousNotice, "unavailable");
  assert.equal(collapsed.currentNotice, "none");
  assert.equal(collapsed.currentStatus, undefined);
  await details.click();
  await report({ ...snapshot(false), requestId: "b".repeat(32) });
  const expanded = await page.evaluate(() => window.receipts[1]);
  assert.equal(expanded.panel, "visible");
  assert.equal(expanded.previousStatus, "ok");
  assert.equal(expanded.currentStatus, "warning");
  assert.equal(expanded.currentNotice, "unavailable");
  await report({ ...snapshot(true), projectPath: "E:/other/Avatar", requestId: "c".repeat(32) });
  assert.equal(await page.evaluate(() => window.receipts[2].panel), "different_project");
  await page.evaluate(data => window.resolvePoll({ ...data, ok: true }), snapshot(true));
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await row.getAttribute("data-vrcforge-unity-row-status"), "warning");
  assert.equal(await notice.count(), 1, "a different project or a late poll must not overwrite Doctor");
  await show("ready");
  await page.evaluate(() => { delete window.__TAURI_INTERNALS__; });
  console.log("Doctor sidebar notices, collapsed and visible rows, project scope and stale polls passed");
}
