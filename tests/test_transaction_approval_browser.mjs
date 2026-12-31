import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";

const { chromium } = createRequire(import.meta.url)(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: { resolveDir: process.cwd(), loader: "tsx", contents: `
    import { createRoot } from "react-dom/client";
    import { flushSync } from "react-dom";
    import { initializeI18n, setLocale } from "./src/i18n";
    import { PendingApprovalsStrip } from "./src/components/approvals/pending-approvals-strip";
    import { ScopedPendingApprovalCard } from "./src/components/approvals/scoped-pending-approval-card";
    import { InlineApprovalCard, buildDurableTimelineRows } from "./src/components/chat/conversation-timeline";

    const root = createRoot(document.querySelector("main"));
    window.show = async (approval, locale) => {
      await initializeI18n();
      await setLocale(locale);
      const args = { approvals: [approval], actions: {} };
      const event = { id:"event", kind:"tool_result", sequence:1, timestamp:new Date().toISOString(),
        payload: { actionId:"a", tool:approval.targetTool, status:"awaiting_approval" } };
      const steps = [{ actionId:"a", result:{ status:"pending", approval } }];
      flushSync(() => root.render(<>
        <div id="scoped"><ScopedPendingApprovalCard {...args}/></div>
        <div id="strip"><PendingApprovalsStrip {...args}/></div>
        <div id="inline"><InlineApprovalCard approval={approval}/></div>
        <div id="timeline">{buildDurableTimelineRows([event], 1, steps,
          { activeApprovalId:approval.id, processOpen:true, live:true })}</div>
      </>));
    };
  ` }, bundle: true, write: false, jsx: "automatic", platform: "browser",
});

const scope = {
  project: "E:/Sample", scene: "Assets/Main.unity", sceneHandle: 27,
  objects: { "object-42": "Root/Target" }, directories: ["Assets/NewFolder"],
  existing: ["Assets/Main.unity", "Assets/Main.unity.meta"], absent: ["Assets/NewFolder.meta"],
  saveCallbacksMayAffectOtherAssets: true,
  diff: [
    { id: "first", op: "create", before: {}, after: { name: "Child" } },
    { id: "next", op: "parent", before: { parent: null }, after: { target: "object-42", parent: { $ref: "first.object" } } },
  ],
};
const writeGroup = {
  checkpoint: "full_project",
  writers: [
    { id: "next", sourceStepId: "link", tool: "attach_tool" },
    { id: "first", sourceStepId: "build", tool: "create_tool" },
  ],
  reads: [{ stepId: "lookup", runtimeTool: "inspect" }],
};
const approval = { id: "review", status: "pending", targetTool: "vrcforge_execute_transaction",
  explicitApprovalReason: "第二项写入超出了所选范围。", preview: { scope, writeGroup } };
const browser = await chromium.launch({ channel: "msedge", headless: true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  await page.setContent("<main></main>");
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const show = async (value, lang = "zh-CN") => {
    await page.evaluate(([a, l]) => window.show(a, l), [value, lang]);
  };
  await show(approval);
  await page.locator("#timeline [data-activity-toggle]").last().click();
  for (const entry of ["scoped", "strip", "inline", "timeline"]) {
    const card = page.locator("#" + entry);
    const text = await card.innerText();
    assert.equal(text.split(approval.explicitApprovalReason).length, 2, entry + " should show the reason once");
    for (const value of [scope.project, scope.scene, "Root/Target", "Assets/NewFolder", "Assets/Main.unity.meta",
      "Assets/NewFolder.meta", "first.object", "lookup", "inspect", "整个项目", "保存回调", "残留", "另行批准"]) {
      assert.ok(text.includes(value), entry + " missing " + value);
    }
    const rows = await card.locator("section:has(> strong)").allInnerTexts();
    assert.match(rows[0], /build.*create_tool/s);
    assert.match(rows[1], /link.*attach_tool/s);
    assert.equal(await card.locator('input[type="checkbox"]').count(), 0);
  }
  const inline = page.locator("#inline");
  await show({ ...approval, preview: { scope } });
  assert.match(await inline.innerText(), /未知/);
  assert.doesNotMatch(await inline.innerText(), /整个项目|create_tool/);
  await show({ ...approval, preview: { ...approval.preview, writeGroup: { checkpoint: "exact_files", writers: [] } } });
  assert.match(await inline.innerText(), /列出.*文件/);
  assert.match(await inline.innerText(), /未知/);
  for (const [locale, note] of [["zh-TW", "另行批准"], ["ja-JP", "別途承認"], ["en-US", "separate approval"]]) {
    await show(approval, locale);
    assert.ok((await inline.innerText()).includes(note), locale);
  }
  await show({ ...approval, taskContext: { checkpointUserPolicy: {
    schema: "vrcforge.user_checkpoint_policy.v1", status: "skipped_by_user",
    source: "user_message", sourceQuote: "Skip this checkpoint",
  } } });
  assert.match(await inline.innerText(), /Skip this checkpoint/);
  assert.doesNotMatch(await inline.innerText(), /整个项目/);
  await show({ ...approval, targetTool: "vrcforge_create_gameobject" });
  assert.doesNotMatch(await inline.innerText(), /Root\/Target|create_tool|另行批准/);
  console.log("Transaction approval review passed in four entry points.");
} finally {
  await browser.close();
}
