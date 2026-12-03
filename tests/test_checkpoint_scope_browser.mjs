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
      import { RecoveryAttentionBanner } from "./src/components/checkpoints/recovery-attention-banner";
      import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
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
      function RecoveryFixture() {
        const [view, setView] = useState("chat");
        const controller = useCheckpointWorkspaceController({
          endpoint: "http://recovery.test", runtimeConnected: true, activeView: view,
          activeProjectPath: projectRoot, setActiveView: setView, startRuntime: async () => null,
          refresh: async () => {}, setError: noop,
        });
        return <section id="recovery">
          <RecoveryAttentionBanner recoveries={controller.interruptedRecoveries}
            busyId={controller.recoveryBusyId} onPreviewRecovery={controller.previewRecovery}
            onRecheckRecovery={controller.recheckRecovery} recheckFailure={controller.recoveryRecheckFailure}
            onResolveRecovery={controller.resolveRecovery} onOpenCheckpoints={controller.openCheckpoints} />
          <output data-testid="recovery-state">{controller.interruptedRecoveries.map(r => [r.id, r.status, Boolean(r.needsUserAttention), Boolean(r.reminderDismissed)].join(":")).join(",")}</output>
          {view === "checkpoints" && <CheckpointWorkspace checkpoints={[]} selectedProjectPath={projectRoot}
            canCreateAdjustment={false} interruptedRecoveries={controller.interruptedRecoveries}
            adjustmentCheckpoints={[]} preview={null} recoveryPreview={controller.recoveryPreview}
            adjustmentPreview={null} loading={false} restoringId="" recoveryBusyId={controller.recoveryBusyId}
            adjustmentBusyId="" message="" recoveryMessage={controller.recoveryMessage} adjustmentMessage=""
            onRefresh={noop} onPreview={noop} onRestore={noop} onPreviewRecovery={controller.previewRecovery}
            onRestoreRecovery={controller.restoreRecovery} onCloseRecoveryPreview={controller.closeRecoveryPreview}
            onExportRecoveryBundle={noop} onResolveRecovery={controller.resolveRecovery}
            onCreateAdjustment={noop} onPreviewAdjustment={noop} onSelectAdjustment={noop}
            onApplyAdjustment={noop} onOverwriteAdjustment={noop} onRenameAdjustment={noop} onDeleteAdjustment={noop} />}
        </section>;
      }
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
        return <><AppTooltipLayer /><button onClick={() => controller.restoreCheckpoint("partial")}>Test partial restore</button>
          <output>{controller.checkpointMessage}</output><CheckpointWorkspace checkpoints={checkpoints} selectedProjectPath={projectRoot} canCreateAdjustment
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
          onRenameAdjustment={noop} onDeleteAdjustment={noop} /><ScopedListFixture /><RecoveryFixture /></>;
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
  const recovery = {
    id: "partial", status: "partial", needsUserAttention: true, checkpointId: "recovery-snapshot",
    operationLabel: "EarlierImport.zip", createdAt: "2026-11-07T10:25:00.000Z",
    affectedTargets: ["Assets/NewScene.unity"], unverifiedTargets: ["Packages/BuiltIn/Example.cs"],
  };
  const archive = { id: recovery.checkpointId, strategy: "archive", pathspecs: ["Assets", "Packages", "ProjectSettings"] };
  const changedFiles = ["A\tAssets/NewScene.unity", "A\tAssets/NewScene.unity.meta",
    "M\tAssets/Rig.prefab", "D\tProjectSettings/Settings.asset"];
  const recoveryRequests = [];
  const recheckRequests = [];
  let recoverySettled = false;
  let finishFirstRecheck;
  const firstRecheckStarted = new Promise(resolve => { finishFirstRecheck = resolve; });
  let previewMode = "missing";
  await page.route("http://recovery.test/**", route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === "/api/app/recoveries") return route.fulfill({ json: { ok: true, recoveries: recoverySettled ? [] : [recovery] } });
    if (pathname === "/api/app/recoveries/partial/recheck") {
      recheckRequests.push(route.request().method());
      const checkedAt = "2026-11-08T16:20:00.000Z";
      if (recheckRequests.length === 1) {
        finishFirstRecheck(() => {
          const recheck = { checkedAt, status: "unverified", reason: "Unity could not confirm the current scene." };
          recovery.lastRecheck = recheck;
          return route.fulfill({ json: { ok: true, settled: false, recheck, recovery } });
        });
        return;
      }
      recoverySettled = true;
      return route.fulfill({ json: { ok: true, settled: true, recheck: { checkedAt, status: "verified" } } });
    }
    if (pathname === "/api/app/recoveries/partial/preview") {
      recoveryRequests.push("preview");
      const fileList = previewMode === "missing" ? {} : {
        changedFiles: previewMode === "truncated" ? changedFiles.slice(0, 1) : changedFiles,
        workingTreeStatus: changedFiles,
      };
      return route.fulfill({ json: { ok: true, recovery, checkpointPreview: { ok: true, checkpoint: archive, ...fileList } } });
    }
    if (pathname === "/api/app/recoveries/partial/restore") {
      recoveryRequests.push("restore");
      return route.fulfill({ json: {
        ok: true, status: "partial", partialRestore: true, what: "Fields restored.", why: "Order unknown.",
        next: { instruction: "Read the component list." },
      } });
    }
    if (pathname === "/api/app/recoveries/partial/resolve") {
      recoveryRequests.push("resolve");
      recovery.needsUserAttention = false;
      recovery.reminderDismissed = true;
      return route.fulfill({ json: { ok: true, dismissed: true, recovery: { ...recovery } } });
    }
    return route.fulfill({ json: { ok: true, checkpoints: [] } });
  });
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
  const bodyCheckpoint = list.getByRole("button", { name: /Body\.mat/ });
  assert.doesNotMatch(await bodyCheckpoint.innerText(), /checkpoint-Body/);
  await bodyCheckpoint.getByText(/Body\.mat/).first().hover();
  const checkpointIdTooltip = page.getByRole("tooltip").getByText("checkpoint-Body", { exact: true });
  await checkpointIdTooltip.waitFor();
  await bodyCheckpoint.click();
  assert.equal(await bodyCheckpoint.getAttribute("aria-pressed"), "true");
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
  const recoveryArea = page.locator("#recovery");
  const recoveryBanner = recoveryArea.locator("[data-vrcforge-recovery-attention-banner]");
  await recoveryBanner.getByText("EarlierImport.zip", { exact: true }).waitFor({ timeout: 2_000 });
  assert.equal(await recoveryBanner.locator("time").getAttribute("datetime"), recovery.createdAt);
  assert.match(await recoveryBanner.innerText(), /Partial write/);
  assert.equal(await recoveryBanner.getByRole("button", { name: "Dismiss reminder", exact: true }).count(), 1);
  await recoveryBanner.getByText("Still unverified: Packages/BuiltIn/Example.cs", { exact: true }).waitFor();
  assert.doesNotMatch(await recoveryBanner.innerText(), /Assets\/NewScene.unity/);
  await recoveryBanner.getByRole("button", { name: "Recheck", exact: true }).click();
  const replyToFirstRecheck = await firstRecheckStarted;
  assert.equal(await recoveryBanner.getByRole("button", { name: "Checking…", exact: true }).isDisabled(), true);
  await replyToFirstRecheck();
  await recoveryBanner.getByRole("status").getByText("Unity could not confirm the current scene.", { exact: true }).waitFor();
  assert.equal(await recoveryArea.locator("[data-vrcforge-checkpoint-detail]").count(), 0);
  assert.deepEqual(recheckRequests, ["POST"]);
  assert.deepEqual(recoveryRequests, []);
  await recoveryBanner.getByRole("button", { name: "Preview Restore", exact: true }).click();
  const recoveryDetails = recoveryArea.locator("[data-vrcforge-checkpoint-detail]");
  await recoveryDetails.getByText("The restore impact could not be verified.", { exact: false }).waitFor();
  assert.equal(await recoveryDetails.getByRole("button", { name: "Confirm Restore", exact: true }).count(), 0);
  assert.deepEqual(recoveryRequests, ["preview"]);
  previewMode = "truncated";
  await recoveryDetails.getByRole("button", { name: "Preview Restore", exact: true }).click();
  await recoveryDetails.getByText("The restore impact could not be verified.", { exact: false }).waitFor();
  assert.equal(await recoveryDetails.getByRole("button", { name: "Confirm Restore", exact: true }).count(), 0);
  assert.deepEqual(recoveryRequests, ["preview", "preview"]);
  previewMode = "complete";
  await recoveryDetails.getByRole("button", { name: "Preview Restore", exact: true }).click();
  const impact = recoveryDetails.locator("[data-vrcforge-recovery-restore-impact]");
  await impact.getByText("Will delete (2)", { exact: true }).waitFor();
  assert.match(await impact.innerText(), /Assets, Packages, ProjectSettings/);
  assert.match(await impact.innerText(), /Assets\/NewScene\.unity\s+Assets\/NewScene\.unity\.meta/);
  assert.match(await impact.innerText(), /Will replace \(1\)\s+Assets\/Rig\.prefab/);
  assert.match(await impact.innerText(), /Will recreate \(1\)\s+ProjectSettings\/Settings\.asset/);
  await recoveryDetails.getByRole("button", { name: "Cancel", exact: true }).click();
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview"]);
  await recoveryArea.getByRole("button", { name: "Preview Restore", exact: true }).last().click();
  await impact.getByText("Will delete (2)", { exact: true }).waitFor();
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview", "preview"]);
  await recoveryDetails.getByRole("button", { name: "Confirm Restore", exact: true }).click();
  await recoveryDetails.getByText("Write partially restored. Fields restored. Order unknown. Read the component list.", { exact: true }).waitFor();
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview", "preview", "restore"]);
  await Promise.all([
    page.waitForRequest(request => request.url().startsWith("http://recovery.test/api/app/recoveries?")),
    recoveryBanner.getByRole("button", { name: "Recheck", exact: true }).click(),
  ]);
  await recoveryBanner.waitFor({ state: "detached" });
  assert.deepEqual(recheckRequests, ["POST", "POST"]);
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview", "preview", "restore"]);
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
  // Verify direct reminder dismissal hides the banner immediately and preserves partial status in Checkpoints.
  recoverySettled = false;
  recovery.needsUserAttention = true;
  recovery.reminderDismissed = false;
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  await recoveryBanner.waitFor();
  await Promise.all([
    page.waitForRequest(request => request.url().startsWith("http://recovery.test/api/app/recoveries/partial/resolve")),
    recoveryBanner.getByRole("button", { name: "Dismiss reminder", exact: true }).click(),
  ]);
  await recoveryBanner.waitFor({ state: "detached" });
  assert.equal(await recoveryArea.getByTestId("recovery-state").innerText(), "partial:partial:false:true");
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview", "preview", "restore", "resolve"]);
} finally {
  await browser.close();
}
