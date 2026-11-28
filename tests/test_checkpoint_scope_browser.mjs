import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || "playwright");
const bundle = await build({
  stdin: {
    resolveDir: fileURLToPath(new URL("..", import.meta.url)),
    loader: "tsx",
    contents: `
      import { useState } from "react";
      import { createRoot } from "react-dom/client";
      import { initializeI18n } from "./src/i18n";
      import { useCheckpointWorkspaceController } from "./src/hooks/use-checkpoint-workspace-controller";
      import { CheckpointWorkspace } from "./src/components/checkpoints/checkpoint-workspace";
      import { useRuntimeWorkspace } from "./src/hooks/use-runtime-workspace";
      const projectRoot = "E:/projects/Avatar Demo";
      const checkpoints = ["Face", "Body"].map((part) => ({
        id: "checkpoint-" + part,
        targetTool: "vrcforge_set_material_texture",
        projectRoot,
        createdAt: "2026-11-08T16:16:42.111Z",
        archiveFiles: ["Assets/Materials/" + part + ".mat", "Assets/Materials/" + part + ".mat.meta"],
        ok: true,
        status: "ready",
      }));
      const noop = () => {};
      function ScopedListFixture() {
        const [path, setPath] = useState("E:/first/Same Name");
        const [view, setView] = useState("checkpoints");
        const controller = useCheckpointWorkspaceController({
          endpoint: "http://checkpoint-race.test", runtimeConnected: true, activeView: view,
          activeProjectPath: path, setActiveView: setView, startRuntime: async () => null,
          refresh: async () => {}, setError: noop,
        });
        const workspace = useRuntimeWorkspace({
          endpoint: "http://checkpoint-race.test", runtimeConnected: true, sessionId: "",
          activeRuntimeProjectPath: path, sending: false, pendingApprovals: 0,
          setBootstrap: noop, setAgentApprovals: noop, setError: noop,
        });
        return <section>
          <button onClick={() => setPath("E:/second/Same Name")}>Switch checkpoint project</button>
          <button onClick={() => setView("chat")}>Leave checkpoints</button>
          <button onClick={controller.openCheckpoints}>Reopen checkpoints</button>
          <button onClick={() => void workspace.refreshWorkspaceDiff()}>Read workspace diff</button>
          <output id="scoped-checkpoints">{controller.checkpoints.map(item => item.id).join(",")}</output>
          <output id="scoped-diff">{workspace.workspaceDiff?.patch || ""}</output>
        </section>;
      }
      function Fixture() {
        const [preview, setPreview] = useState(null);
        const controller = useCheckpointWorkspaceController({endpoint: "http://checkpoint.test", runtimeConnected: false,
          activeView: "chat", activeProjectPath: "", setActiveView: noop, startRuntime: async () => null,
          refresh: async () => {}, setError: noop});
        return <><button onClick={() => controller.restoreCheckpoint("partial")}>Test partial restore</button>
          <button onClick={() => controller.restoreRecovery("partial")}>Test recovery banner</button>
          <output>{controller.recoveryMessage}</output><output>{controller.checkpointMessage}</output><CheckpointWorkspace checkpoints={checkpoints} selectedProjectPath={projectRoot} canCreateAdjustment
          interruptedRecoveries={[]} adjustmentCheckpoints={[]} preview={preview} recoveryPreview={null}
          adjustmentPreview={null} loading={false} restoringId="" recoveryBusyId="" adjustmentBusyId=""
          message="" recoveryMessage="" adjustmentMessage="" onRefresh={noop}
          onPreview={(id) => {
            const checkpoint = checkpoints.find((item) => item.id === id);
            setPreview({ ok: true, checkpoint, changedFiles: ["M\\t" + checkpoint.archiveFiles[0]], workingTreeStatus: ["?? Assets/Temporary.txt"] });
          }}
          onManageStorage={() => { window.managingStorage = true; }}
          onRestore={(id) => { window.restored = id; }} onPreviewRecovery={noop} onRestoreRecovery={noop}
          onExportRecoveryBundle={noop} onResolveRecovery={noop} onCreateAdjustment={noop} onPreviewAdjustment={noop}
          onSelectAdjustment={noop} onApplyAdjustment={noop} onOverwriteAdjustment={noop}
          onRenameAdjustment={noop} onDeleteAdjustment={noop} /><ScopedListFixture /></>;
      }
      void initializeI18n().then(() => createRoot(document.getElementById("root")).render(<Fixture />));
    `,
  },
  bundle: true,
  write: false,
  jsx: "automatic",
  define: { "import.meta.url": JSON.stringify("http://checkpoint-race.test/fixture.js") },
});

const browser = await chromium.launch({ headless: true, channel: "msedge" });
try {
  const page = await browser.newPage({ locale: "en-US" });
  let checkpointA;
  let checkpointB = "project-b";
  let patchA;
  await page.route("http://checkpoint-race.test/**", route => {
    const request = new URL(route.request().url());
    if (request.pathname === "/api/app/checkpoints") {
      if (request.searchParams.get("projectRoot") === "E:/first/Same Name") {
        checkpointA = () => route.fulfill({ json: { ok: true, checkpoints: [{ id: "project-a" }] } });
        return;
      }
      assert.equal(request.searchParams.get("projectRoot"), "E:/second/Same Name");
      return route.fulfill({ json: { ok: true, checkpoints: [{ id: checkpointB }] } });
    }
    if (request.pathname === "/api/app/workspace/diff") {
      if (request.searchParams.get("root") === "E:/first/Same Name") {
        patchA = () => route.fulfill({ json: { ok: true, patch: "patch from A" } });
        return;
      }
      assert.equal(request.searchParams.get("root"), "E:/second/Same Name");
      return route.fulfill({ json: { ok: true, patch: "patch from B" } });
    }
    return route.fulfill({ json: { ok: true, checkpoints: [], recoveries: [] } });
  });
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const list = page.locator("[data-vrcforge-checkpoint-list]");
  const detail = page.locator("[data-vrcforge-checkpoint-detail]");
  assert.match(await list.innerText(), /Face\.mat[\s\S]*Body\.mat/);
  assert.match(await detail.innerText(), /Restore Preview/);
  await list.getByRole("button", { name: /Body\.mat/ }).click();
  assert.equal(await list.getByRole("button", { name: /Body\.mat/ }).getAttribute("aria-pressed"), "true");
  const previewText = await detail.innerText();
  assert.match(previewText, /Body\.mat[\s\S]*Changed files \(1\)[\s\S]*Assets\/Materials\/Body\.mat/);
  assert.doesNotMatch(previewText, /Temporary\.txt|vrcforge_set_material_texture/);
  await detail.getByText("Working tree (1)", { exact: true }).click();
  assert.match(await detail.innerText(), /Temporary\.txt/);
  assert.equal(await page.evaluate(() => window.restored), undefined);
  await detail.getByRole("button", { name: "Restore", exact: true }).click();
  assert.equal(await page.evaluate(() => window.restored), "checkpoint-Body");
  await list.getByRole("button", { name: /Manage storage|checkpoint\.manageStorage/ }).click();
  assert.equal(await page.evaluate(() => window.managingStorage), true);
  await page.route("http://checkpoint.test/**", route => route.fulfill({json: {
    ok: true, status: "partial", partialRestore: true, what: "Fields restored.", why: "Order unknown.",
    next: {instruction: "Read the component list."}
  }}));
  await page.getByRole("button", {name: "Test partial restore"}).click();
  await page.getByText("Checkpoint partially restored. Fields restored. Order unknown. Read the component list.", {exact: true}).waitFor();
  await page.getByRole("button", {name: "Test recovery banner"}).click();
  await page.getByText("Interrupted write partially restored. Fields restored. Order unknown. Read the component list.", {exact: true}).waitFor({timeout: 3000});
  const scopedList = page.locator("#scoped-checkpoints");
  assert.equal(typeof checkpointA, "function");
  await Promise.all([
    page.waitForRequest(request => request.url().startsWith("http://checkpoint-race.test/api/app/workspace/diff"), { timeout: 3000 }),
    page.getByRole("button", { name: "Read workspace diff" }).click(),
  ]);
  await page.getByRole("button", { name: "Switch checkpoint project" }).click();
  await page.getByText("project-b", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Read workspace diff" }).click();
  await page.getByText("patch from B", { exact: true }).waitFor();
  assert.equal(typeof patchA, "function");
  await patchA();
  await checkpointA();
  checkpointB = "project-b-new";
  await page.getByRole("button", { name: "Leave checkpoints" }).click();
  assert.equal(await scopedList.innerText(), "project-b");
  assert.equal(await page.locator("#scoped-diff").innerText(), "patch from B");
  await page.getByRole("button", { name: "Reopen checkpoints" }).click();
  await page.getByText("project-b-new", { exact: true }).waitFor();
} finally {
  await browser.close();
}
