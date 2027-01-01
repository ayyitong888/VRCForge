import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import postcss from "postcss";
import tailwind from "tailwindcss";
import { chromium } from "playwright";
import Module from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

globalThis.window ??= globalThis;

const bundle = await build({
  stdin: {
    resolveDir: process.cwd(),
    loader: "tsx",
    contents: `
      import React from "react";
      import { renderToStaticMarkup } from "react-dom/server";
      import i18n, { initializeI18n, setLocale } from "./src/i18n";
      export { i18n, initializeI18n, setLocale };
      export { toolOperationDisplayKey } from "./src/lib/chat-timeline-presentation";
      export { projectProcessRounds } from "./src/lib/chat-process-rounds";
      export { formatUnifiedDuration, stripSubAgentMarkdown, subAgentLocalizedName } from "./src/lib/subagent-ui";
      export { formatLocalMessageTime } from "./src/lib/message-time";
      import { ConversationCard } from "./src/components/chat/conversation-card";
      import { ToolInvocationOutput } from "./src/components/chat/chat-tool-detail";
      import { SubAgentStartRow } from "./src/components/subagents/sub-agent-start-row";
      import { SubAgentSidebar } from "./src/components/subagents/sub-agent-sidebar";
      import { SubAgentWorkspaceSurface } from "./src/components/subagents/sub-agent-workspace-surface";
      import { SubAgentConversation } from "./src/components/subagents/sub-agent-conversation";
      import { QuestionCaptureGallery } from "./src/features/chat/questions/question-capture-gallery";
      import { I18nextProvider } from "react-i18next";

      const wrap = (node) => renderToStaticMarkup(<I18nextProvider i18n={i18n}>{node}</I18nextProvider>);
      export const renderCard = (props) => wrap(<ConversationCard {...props} />);
      export const renderToolOutput = (props) => wrap(<ToolInvocationOutput {...props} />);
      export const renderSubAgentStartRow = (props) => wrap(<SubAgentStartRow {...props} />);
      export const renderSubAgentSidebar = (props) => wrap(<SubAgentSidebar {...props} />);
      export const renderSubAgentSurface = (props) => wrap(<SubAgentWorkspaceSurface {...props} />);
      export const renderSubAgentConversation = (props) => wrap(<SubAgentConversation {...props} />);
      export const renderQuestionGallery = (props) => wrap(<QuestionCaptureGallery {...props} />);
    `,
  },
  bundle: true,
  write: false,
  platform: "node",
  format: "cjs",
  jsx: "automatic",
  external: ["react", "react-dom/server", "react/jsx-runtime"],
});

const filename = fileURLToPath(new URL("./batch3-ui-polish.cjs", import.meta.url));
const compiled = new Module(filename);
compiled.paths = Module._nodeModulePaths(process.cwd());
compiled._compile(bundle.outputFiles[0].text, filename);

const {
  initializeI18n,
  setLocale,
  toolOperationDisplayKey,
  projectProcessRounds,
  formatUnifiedDuration,
  stripSubAgentMarkdown,
  subAgentLocalizedName,
  formatLocalMessageTime,
  renderCard,
  renderToolOutput,
  renderSubAgentStartRow,
  renderSubAgentSidebar,
  renderSubAgentSurface,
  renderSubAgentConversation,
  renderQuestionGallery,
} = compiled.exports;

await initializeI18n("zh-CN");
await setLocale("zh-CN");

// 1. Unity tool label classification (no longer misclassified as inspectScene)
assert.equal(toolOperationDisplayKey("unity_refresh_asset_database"), "agent.timeline.refreshAssets");
assert.equal(toolOperationDisplayKey("unity_scan_wardrobe"), "agent.timeline.scanWardrobe");
assert.equal(toolOperationDisplayKey("unity_read_installed_skill"), "agent.timeline.readSkill");

// 2. Process round failure count uses authoritative pre-truncation timelineFailureCount and excludes recovered failures
{
  const items = [
    {
      id: "seg-1",
      type: "agent",
      timeline: [
        { id: "e1", kind: "tool_result", sequence: 1, timestamp: "2026-12-24T01:00:01Z", payload: { tool: "unity_inspect", actionId: "a1", status: "failed" } },
        { id: "e2", kind: "tool_result", sequence: 2, timestamp: "2026-12-24T01:00:02Z", payload: { tool: "unity_inspect", actionId: "a2", status: "ok", correctionForActionId: "a1" } },
        { id: "e3", kind: "tool_result", sequence: 3, timestamp: "2026-12-24T01:00:03Z", payload: { tool: "unity_edit", actionId: "a3", status: "denied" } },
      ],
      response: {
        sessionId: "s1",
        clientTurnId: "t1",
        timelineTruncated: true,
        timelineFailureCount: 4,
        plan: { reply: "Done." },
      },
    },
    {
      id: "seg-2",
      type: "agent",
      timeline: [
        { id: "e4", kind: "tool_result", sequence: 1, timestamp: "2026-12-24T01:00:10Z", payload: { tool: "unity_edit", actionId: "a4", status: "rollback_failed" } },
      ],
      response: {
        sessionId: "s1",
        clientTurnId: "t2",
        parentClientTurnId: "t1",
        continuationSource: "sub_agent_finished",
        plan: { reply: "Finished." },
      },
    },
  ];
  const { items: ordered, rounds } = projectProcessRounds(items);
  const round = rounds.get(ordered[0]);
  assert.ok(round, "continuation segments share a single process round");
  assert.equal(rounds.get(ordered[1]), round);
  // seg-1 max(local=1 [a3 denied; a1 recovered], server=4) = 4; seg-2 local=1 (rollback_failed) -> total 5
  assert.equal(round.failures, 5);
}

// 3. Collapsed turn hides settled partial, keeps rollback_failed, shows pre-truncation failure count, and formats uniform 2-digit hour
{
  const captureUri = `vrcforge://scene-capture-preview/8d886299-9be1-4baf-8e1f-e205f3a8e5fc?context=runtime%3As1&revision=1&store=${"1".repeat(32)}`;
  const timestamp = "2026-12-24T02:46:00";
  const expectedTime = formatLocalMessageTime(timestamp, "zh-CN");
  assert.match(expectedTime, /^02:46$/);
  const item = {
    id: "turn-collapsed",
    type: "agent",
    timestamp,
    elapsedSeconds: 45,
    timeline: [
      { id: "c1", kind: "tool_call", sequence: 1, timestamp: "2026-12-24T02:45:01Z", payload: { tool: "unity_capture_screenshot", actionId: "cap1", status: "started" } },
      { id: "r1", kind: "tool_result", sequence: 2, timestamp: "2026-12-24T02:45:02Z", payload: { tool: "unity_capture_screenshot", actionId: "cap1", status: "ok", captures: [{ angle: "front", preview: { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "8d886299-9be1-4baf-8e1f-e205f3a8e5fc", resourceUri: captureUri } }] } },
      { id: "r2", kind: "tool_result", sequence: 3, timestamp: "2026-12-24T02:45:03Z", payload: { tool: "unity_refresh_asset_database", actionId: "ref1", status: "partial" } },
      { id: "r3", kind: "tool_result", sequence: 4, timestamp: "2026-12-24T02:45:04Z", payload: { tool: "unity_save_scene", actionId: "rb1", status: "rollback_failed" } },
    ],
    response: {
      sessionId: "s1",
      clientTurnId: "t-collapsed",
      completedAt: timestamp,
      timelineTruncated: true,
      timelineFailureCount: 3,
      model: "gpt-6.3-astra",
      plan: { reply: "已完成。" },
    },
  };
  const collapsedHtml = renderCard({ item });
  assert.ok(collapsedHtml.includes("含 3 次失败记录"), "collapsed standalone turn uses timelineFailureCount");
  assert.ok(!collapsedHtml.includes("data-agent-capture-images"), "capture gallery stays hidden while collapsed");
  assert.ok(!collapsedHtml.includes("unity_refresh_asset_database"), "settled partial tool stays inside collapsed process");
  assert.ok(collapsedHtml.includes("回滚失败") || collapsedHtml.includes("unity_save_scene"), "rollback_failed remains visible");
  assert.ok(collapsedHtml.includes(expectedTime), "footer timestamp uses consistent 2-digit hour");

  // Expanded turn: capture gallery is merged inside tool group (not rendered as sibling before expanding tool group),
  // generic "Prepared a shell step..." does not overwrite multi-tool Chinese summary,
  // web_search target extracts query, and subagent_dispatch failure uses danger tone.
  const expandedItem = {
    id: "turn-expanded",
    type: "streaming",
    clientTurnId: "t-exp",
    text: "",
    timeline: [
      { id: "s1", kind: "command", sequence: 1, timestamp: "2026-12-24T02:45:01Z", payload: { tool: "run_shell", actionId: "sh1", status: "not_executed", label: "Prepared a shell step for the requested task." } },
      { id: "s2", kind: "tool_result", sequence: 2, timestamp: "2026-12-24T02:45:02Z", payload: { tool: "unity_capture_screenshot", actionId: "cap2", status: "ok", captures: [{ angle: "front", preview: { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "8d886299-9be1-4baf-8e1f-e205f3a8e5fc", resourceUri: captureUri } }] } },
      { id: "s3", kind: "tool_result", sequence: 3, timestamp: "2026-12-24T02:45:03Z", payload: { tool: "vrcforge_resume_subagent", actionId: "res1", status: "failed" } },
    ],
  };
  const liveHtml = renderCard({ item: expandedItem });
  assert.ok(!liveHtml.includes("Prepared a shell step for the requested task."), "generic English shell title must not overwrite multi-tool Chinese summary");
  assert.ok(!liveHtml.includes("data-agent-capture-images"), "capture gallery is merged inside the tool group, not a sibling row");
  assert.ok(liveHtml.includes("data-subagent-dispatch-failed"), "failed subagent dispatch marks failure attribute");
  assert.ok(liveHtml.includes("text-destructive"), "failed subagent dispatch uses danger tone");
  assert.ok(liveHtml.includes("data-agent-process-row"), "process rows carry unified data-agent-process-row hook");

  // Detail card renders capture previews and localized tool header (not English "Tool").
  const detailHtml = renderToolOutput({
    invocation: { id: "r1", kind: "tool", label: "unity_capture_screenshot", status: "ok", startedAt: "2026-12-24T02:45:01Z" },
    detail: { ok: true, captures: [{ angle: "front", preview: { schema: "vrcforge.scene_capture_preview.v1", mimeType: "image/png", captureId: "8d886299-9be1-4baf-8e1f-e205f3a8e5fc", resourceUri: captureUri } }] },
  });
  assert.ok(detailHtml.includes("data-agent-tool-detail-captures"), "tool detail card embeds capture preview thumbnails");
  assert.ok(detailHtml.includes("截取画面"), "tool detail header uses localized operation name");
  assert.ok(!detailHtml.includes(">Tool<"), "tool detail header does not render bare English Tool");
}

// 4–5. Spacing and SubAgentStartRow: 1-member with onOpen opens directly on 1 click; 2-member keeps expandable list
{
  const ev1 = { id: "subagent-event-task-1-1", kind: "subagent", sequence: 1, timestamp: "2026-12-24T01:00:00Z", payload: { label: "Execution worker", subagentStatus: "completed", subagentRole: "execution_worker" } };
  const ev2 = { id: "subagent-event-task-2-1", kind: "subagent", sequence: 2, timestamp: "2026-12-24T01:00:01Z", payload: { label: "Read-only LLM sub-agent", subagentStatus: "completed", subagentRole: "read_only" } };
  const singleHtml = renderSubAgentStartRow({ events: [ev1], onOpen: () => {} });
  assert.ok(!singleHtml.includes("aria-expanded"), "1-member row with onOpen is direct 1-click without nested expand");
  // Exercise the product stylesheet on rendered rows, including the nested process layout.
  const gallery = renderQuestionGallery({
    captures: [{ resourceUri: "vrcforge://scene-capture-preview/abc", label: "Front", sessionId: "s1", clientTurnId: "t1" }],
  });
  const { css } = await postcss([tailwind]).process(await readFile("src/styles.css", "utf8"), { from: "src/styles.css" });
  const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
  try {
    const page = await browser.newPage();
    await page.route("**/*", route => route.abort());
    await page.setContent(`
      <div data-vrcforge-turn-timeline>${singleHtml}${singleHtml}</div>
      <div data-agent-process-body>${singleHtml}${singleHtml}</div>
      ${gallery}
    `);
    await page.addStyleTag({ content: css });
    const gaps = await page.locator("[data-agent-process-row] + [data-agent-process-row]").evaluateAll(rows =>
      rows.map(row => row.getBoundingClientRect().top - row.previousElementSibling.getBoundingClientRect().bottom));
    assert.deepEqual(gaps, [4, 4]);
    assert.deepEqual(await page.locator("[data-question-capture-previews]").evaluate(element => {
      const style = getComputedStyle(element);
      return [style.marginTop, style.marginBottom];
    }), ["10px", "0px"]);
  } finally {
    await browser.close();
  }
  assert.ok(singleHtml.includes("data-agent-process-row"));
  const multiHtml = renderSubAgentStartRow({ events: [ev1, ev2], onOpen: () => {} });
  assert.ok(multiHtml.includes('aria-expanded="false"'), "multi-member row keeps expandable disclosure");
}

// 6. SubAgentSidebar + SubAgentWorkspaceSurface + SubAgentConversation polish
{
  assert.equal(formatUnifiedDuration(231), "3分51秒");
  assert.equal(formatUnifiedDuration(45), "45秒");
  assert.equal(stripSubAgentMarkdown("**已完成**：`Assets/Test.mat` 检查"), "已完成：Assets/Test.mat 检查");

  const t1 = {
    id: "w-1",
    childSessionId: "sess-1",
    handler: "llm_worker",
    role: "llm_worker",
    displayName: "Execution worker",
    task: "检查脸部贴图",
    status: "completed",
    canResume: true,
    summary: "Worker finished.",
    model: "gpt-6.3-astra",
    reportedModel: "gpt-6.3-astra",
    providerRoute: { model: "gpt-6.3-astra" },
    result: { rawResult: { clientTurnId: "w-1", turnId: "t-1", sessionId: "sess-1", model: "gpt-6.3-astra", completedAt: "2026-12-24T01:02:00Z", plan: { reply: "已完成。" } } },
    startedAt: "2026-12-24T01:00:00Z",
    stoppedAt: "2026-12-24T01:02:00Z",
    updatedAt: "2026-12-24T01:02:00Z",
  };
  const t1Turn2 = {
    ...t1,
    id: "w-1-turn2",
    task: "补充验证切换",
    summary: "**已完成** 全部切换验证",
    result: { rawResult: { clientTurnId: "w-1-turn2", turnId: "t-2", sessionId: "sess-1", model: "gpt-6.3-astra", completedAt: "2026-12-24T01:06:51Z", plan: { reply: "全部验证完成。" } } },
    startedAt: "2026-12-24T01:05:00Z",
    stoppedAt: "2026-12-24T01:06:51Z",
    updatedAt: "2026-12-24T01:06:51Z",
  };
  const t2 = {
    ...t1,
    id: "w-2",
    childSessionId: "sess-2",
    task: "整理衣柜穿模",
    summary: "Worker finished.",
    startedAt: "2026-12-24T01:10:00Z",
    stoppedAt: "2026-12-24T01:10:45Z",
    updatedAt: "2026-12-24T01:10:45Z",
  };
  assert.equal(subAgentLocalizedName(t1, []), "执行子代理");

  const sidebarHtml = renderSubAgentSidebar({
    openThread: false,
    loading: false,
    error: "",
    tasks: [t1, t1Turn2, t2],
    selected: null,
    roles: [],
    busyTaskIds: new Set(),
    onSelect: () => {},
    onBack: () => {},
    onClose: () => {},
    onRetry: () => {},
    onCancel: () => {},
    onResume: async () => true,
    onMerge: () => {},
  });
  assert.ok(sidebarHtml.includes("执行子代理"), "sidebar localizes Execution worker");
  assert.ok(sidebarHtml.includes("检查脸部贴图") && sidebarHtml.includes("整理衣柜穿模"), "duplicate names with different tasks are disambiguated");
  assert.ok(!sidebarHtml.includes("Worker finished."), "generic Worker finished. summary is skipped");
  assert.ok(!sidebarHtml.includes("**已完成**"), "Markdown formatting is stripped from sidebar summary");
  assert.ok(sidebarHtml.includes("3分51秒"), "multi-turn thread sums turn durations into unified format (120s + 111s = 231s)");
  assert.ok(sidebarHtml.includes("shrink-0") && sidebarHtml.includes("data-subagent-assigned-model"), "model badge will not squash");

  // Duplicate names with IDENTICAL tasks should NOT append redundant task suffix.
  const identicalHtml = renderSubAgentSidebar({
    openThread: false,
    loading: false,
    error: "",
    tasks: [
      { ...t1, id: "dup-1", childSessionId: "dup-s1", displayName: "Worker X", task: "Same task", summary: "Done 1" },
      { ...t1, id: "dup-2", childSessionId: "dup-s2", displayName: "Worker X", task: "Same task", summary: "Done 2" },
    ],
    selected: null,
    roles: [],
    busyTaskIds: new Set(),
    onSelect: () => {},
    onBack: () => {},
    onClose: () => {},
    onRetry: () => {},
    onCancel: () => {},
    onResume: async () => true,
    onMerge: () => {},
  });
  assert.ok(!identicalHtml.includes(" · Same task"), "identical tasks do not emit redundant suffix");

  // Workspace surface: dedupes identical assigned & reported model, uses worker resume placeholder.
  const surfaceHtml = renderSubAgentSurface({
    tasks: [t1, t1Turn2],
    selected: t1Turn2,
    roles: [],
    busyTaskIds: new Set(),
    onClose: () => {},
    onRetry: () => {},
    onCancel: () => {},
    onResume: async () => true,
    onMerge: () => {},
  });
  assert.ok(surfaceHtml.includes("执行子代理"), "surface header localizes display name");
  assert.ok(!surfaceHtml.includes("data-subagent-assigned-model"), "identical assigned model is deduped against reported model");
  assert.ok(surfaceHtml.includes("接下来希望它继续执行什么？"), "llm_worker uses resumeWorkerPlaceholder");

  // Multi-turn SubAgentConversation shows per-turn actions (not compactAgentReply=true), while single-turn stays compact.
  const singleConvHtml = renderSubAgentConversation({
    endpoint: "",
    turns: [t1],
    onCopyItem: async () => true,
  });
  const multiConvHtml = renderSubAgentConversation({
    endpoint: "",
    turns: [t1, t1Turn2],
    onCopyItem: async () => true,
  });
  assert.ok(!singleConvHtml.includes("gpt-6.3-astra"), "single-turn subagent conversation stays compact");
  assert.ok(multiConvHtml.includes("gpt-6.3-astra"), "multi-turn subagent conversation renders per-turn footer metadata");
}

console.log("PASS Batch 3 UI polish, merged captures, unified spacing, failure counts, and sub-agent localization");
