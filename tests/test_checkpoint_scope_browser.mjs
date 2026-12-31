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
      import i18n from "./src/i18n";
      import { presentApproval } from "./src/lib/approval-presentation";
      import { useApprovalExecution } from "./src/features/approvals/use-approval-execution";
      import { previewAdjustmentCheckpoint } from "./src/lib/api/checkpoints";
      import { useCheckpointViews } from "./src/features/checkpoints/use-checkpoint-views";
      import { useCheckpointWorkspaceController } from "./src/hooks/use-checkpoint-workspace-controller";
      import { CheckpointWorkspace } from "./src/components/checkpoints/checkpoint-workspace";
      import { RecoveryAttentionBanner } from "./src/components/checkpoints/recovery-attention-banner";
      import { AppTooltipLayer } from "./src/components/ui/app-tooltip";
      import { useRuntimeWorkspace } from "./src/hooks/use-runtime-workspace";
      window.previewAdjustment = previewAdjustmentCheckpoint;
      const projectRoot = "E:/projects/Avatar Demo";
      const checkpoints = ["Face", "Body"].map((part) => ({
        id: "checkpoint-" + part,
        targetTool: "vrcforge_set_material_texture",
        ...(part === "Face" ? { manual: true } : { restoreMode: "operation", afterStateSkippedFiles: ["Assets/Materials/Body.shader"] }),
        projectRoot,
        createdAt: "2026-11-08T16:16:42.111Z",
        archiveFiles: ["Assets/Materials/" + part + ".mat", "Assets/Materials/" + part + ".mat.meta"],
        ok: true,
        status: "ready",
      })).concat({ id: "checkpoint-auto", targetTool: "vrcforge_restore_checkpoint", projectRoot,
        createdAt: "2026-11-08T16:17:42.111Z", ok: true, status: "ready" });
      const noop = () => {};
      function RecoveryFixture() {
        const [view, setView] = useState("chat");
        const [devMode, setDevMode] = useState(false);
        window.setCheckpointDevMode = setDevMode;
        const controller = useCheckpointWorkspaceController({
          endpoint: "http://recovery.test", runtimeConnected: true, activeView: view,
          activeProjectPath: projectRoot, setActiveView: setView, startRuntime: async () => null,
          refresh: async () => {}, setError: noop,
        });
        return <section id="recovery">
          <RecoveryAttentionBanner recoveries={controller.interruptedRecoveries}
            busyId={controller.recoveryBusyId} developerOptionsEnabled onPreviewRecovery={controller.previewRecovery}
            onRecheckRecovery={controller.recheckRecovery} recheckFailure={controller.recoveryRecheckFailure}
            onResolveRecovery={controller.resolveRecovery} onOpenCheckpoints={controller.openCheckpoints} />
          <output data-testid="recovery-state">{controller.interruptedRecoveries.map(r => [r.id, r.status, Boolean(r.needsUserAttention), Boolean(r.reminderDismissed)].join(":")).join(",")}</output>
          {view === "checkpoints" && <CheckpointWorkspace checkpoints={[]} selectedProjectPath={projectRoot}
            canCreateAdjustment={false} interruptedRecoveries={controller.interruptedRecoveries}
            adjustmentCheckpoints={[]} preview={null} recoveryPreview={controller.recoveryPreview}
            adjustmentPreview={null} loading={false} restoringId="" recoveryBusyId={controller.recoveryBusyId}
            adjustmentBusyId="" message="" recoveryMessage={controller.recoveryMessage} adjustmentMessage=""
            developerOptionsEnabled={devMode}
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
        const [error, setError] = useState("");
        const controller = useCheckpointWorkspaceController({
          endpoint: "http://checkpoint-race.test", runtimeConnected: true, activeView: view,
          activeProjectPath: path, setActiveView: setView, startRuntime: async () => null,
          refresh: async () => {}, setError,
        });
        const workspace = useRuntimeWorkspace({
          endpoint: "http://checkpoint-race.test", runtimeConnected: true, sessionId: "",
          activeRuntimeProjectPath: path, sending: false, pendingApprovals: 0,
          applyConfirmedHealth: noop, setAgentApprovals: noop, setError: noop,
        });
        return <section>
          <button onClick={() => setPath("E:/second/Same Name")}>Switch checkpoint project</button>
          <button onClick={() => setPath("E:/first/Same Name")}>Return to first checkpoint project</button>
          <button onClick={() => setView("chat")}>Leave checkpoints</button>
          <button onClick={controller.openCheckpoints}>Reopen checkpoints</button>
          <button onClick={() => void workspace.refreshWorkspaceDiff()}>Read workspace diff</button>
          <output id="scoped-checkpoints">{controller.checkpoints.map(item => item.id).join(",")}</output>
          <output id="scoped-diff">{workspace.workspaceDiff?.patch || ""}</output>
          <button onClick={() => { window.pendingResolve = controller.resolveRecovery("shared"); }}>Dismiss scoped reminder</button>
          <button onClick={() => { window.pendingExport = controller.exportRecoveryBundle("shared"); }}>Export scoped incident</button>
          <output id="scoped-recovery">{controller.interruptedRecoveries.map(item => item.operationLabel + ":" + Boolean(item.reminderDismissed)).join(",")}</output>
          <output id="scoped-busy">{controller.recoveryBusyId}</output>
          <output id="scoped-recovery-message">{controller.recoveryMessage}</output>
          <output id="scoped-error">{error}</output>
        </section>;
      }
      function PreviewRace({ changeEndpoint }) {
        const [path, setPath] = useState("E:/A");
        const [view, setView] = useState("checkpoints");
        const { recoveryNotice, renderCheckpointWorkspace } = useCheckpointViews({
          developerOptionsEnabled: true,
          endpoint: changeEndpoint && path === "E:/B" ? "http://second.test" : "http://preview.test", runtimeConnected: true, activeView: view,
          activeProjectPath: changeEndpoint ? "E:/A" : path, setActiveView: setView, startRuntime: async () => null,
          refresh: async () => {}, setError: noop,
        });
        return <section id="preview-race">
          <button onClick={() => setPath("E:/B")}>Switch to B</button>
          <button onClick={() => setView("chat")}>Back to chat</button>
          {recoveryNotice}
          {view === "checkpoints" && renderCheckpointWorkspace({ canCreateAdjustment: false, onManageStorage: noop })}
        </section>;
      }
      window.mountPreviewRace = changeEndpoint => createRoot(document.getElementById("root")).render(<PreviewRace changeEndpoint={changeEndpoint} />);
      function ScenePrecisionFixture() {
        const [notice, setNotice] = useState("");
        const controller = useCheckpointWorkspaceController({
          endpoint: "http://scene-undo.test", runtimeConnected: true, activeView: "checkpoints",
          activeProjectPath: projectRoot, setActiveView: noop, startRuntime: async () => null,
          refresh: async () => {}, setError: noop,
        });
        const [approvalId, setApprovalId] = useState("apr-scene-1");
        const pendingApproval = {
          id: approvalId,
          status: "pending",
          targetTool: "vrcforge_restore_checkpoint",
          arguments: { checkpointId: "ckpt-scene-ready", preview: false },
          preview: {
            ok: true,
            strategy: "scene_precision",
            rollbackScope: "scene_in_memory",
            touchesDiskFiles: false,
            scenePath: "Assets/Main.unity",
            checkpoint: { id: "ckpt-scene-ready", strategy: "scene_precision", rollbackScope: "scene_in_memory", touchesDiskFiles: false, scenePath: "Assets/Main.unity" },
          },
        };
        const approvalExec = useApprovalExecution({
          endpoint: "http://scene-undo.test",
          activeRuntimeProjectPath: projectRoot,
          checkpointsVisible: true,
          pendingApprovalItems: [pendingApproval],
          externalApprovalItems: [],
          setRuntimeNotice: setNotice,
          setError: noop,
          appendToChat: noop,
          chatIdForSessionId: () => "",
          refresh: async () => setApprovalId("apr-scene-2"),
          refreshRuntimeRuns: async () => {},
          loadCheckpoints: async () => {},
          reloadChatStorageState: async () => true,
        });
        window.sceneApprovalPresentation = {
          scene: presentApproval(pendingApproval, i18n.t.bind(i18n)),
          nonSceneTouchesFalse: presentApproval({
            id: "apr-other-1",
            status: "pending",
            targetTool: "vrcforge_restore_checkpoint",
            arguments: { checkpointId: "ckpt-other" },
            preview: { touchesDiskFiles: false, checkpoint: { id: "ckpt-other", strategy: "local_state_archive" } },
          }, i18n.t.bind(i18n)),
        };
        return <section id="scene-precision-ui">
          <output id="scene-ckpt-msg">{controller.checkpointMessage}</output>
          <output id="scene-approval-notice">{notice}</output>
          <button type="button" onClick={() => void approvalExec.approveShell(approvalId)}>Approve scene restore</button>
          <CheckpointWorkspace
            checkpoints={controller.checkpoints}
            selectedProjectPath={projectRoot}
            canCreateAdjustment={false}
            interruptedRecoveries={[]}
            adjustmentCheckpoints={[]}
            preview={controller.checkpointPreview}
            recoveryPreview={null}
            adjustmentPreview={null}
            loading={controller.loadingCheckpoints}
            restoringId={controller.restoringCheckpointId}
            recoveryBusyId=""
            adjustmentBusyId=""
            message={controller.checkpointMessage}
            recoveryMessage=""
            adjustmentMessage=""
            onRefresh={() => void controller.loadCheckpoints()}
            onPreview={controller.previewCheckpoint}
            onRestore={controller.restoreCheckpoint}
            onPreviewRecovery={noop}
            onRestoreRecovery={noop}
            onExportRecoveryBundle={noop}
            onResolveRecovery={noop}
            onCreateAdjustment={noop}
            onPreviewAdjustment={noop}
            onSelectAdjustment={noop}
            onApplyAdjustment={noop}
            onOverwriteAdjustment={noop}
            onRenameAdjustment={noop}
            onDeleteAdjustment={noop}
          />
        </section>;
      }
      window.mountScenePrecision = () => createRoot(document.getElementById("root")).render(<ScenePrecisionFixture />);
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

async function replayScopedRecoveryExports(page, expectRequest) {
  const startExport = async () => {
    const [route] = await Promise.all([expectRequest(), page.getByRole("button", { name: "Export scoped incident" }).click()]);
    assert.equal(route.request().method(), "POST");
    return route;
  };
  const busy = page.locator("#scoped-busy");
  const message = page.locator("#scoped-recovery-message");
  const error = page.locator("#scoped-error");
  for (const lateReply of [
    { json: { ok: true, bundlePath: "from-A.zip" } },
    { json: { ok: false, error: "Failed export A" } },
    { status: 500, json: { detail: "Late error from A" } },
  ]) {
    await page.getByRole("button", { name: "Return to first checkpoint project" }).click();
    const requestA = await startExport();
    await page.evaluate(() => { window.exportA = window.pendingExport; });
    await page.getByRole("button", { name: "Switch checkpoint project" }).click();
    const requestB = await startExport();
    await requestA.fulfill(lateReply);
    await page.evaluate(() => window.exportA);
    assert.equal(await busy.innerText(), "bundle:shared");
    assert.equal(await message.innerText(), "");
    assert.equal(await error.innerText(), "");
    await requestB.fulfill({ json: { ok: true, bundlePath: "from-B.zip" } });
    await page.evaluate(() => window.pendingExport);
    assert.equal(await message.innerText(), "Incident bundle exported: from-B.zip");
    assert.equal(await busy.innerText(), "");
  }
}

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
  let resolvedB = false;
  let receiveResolveRequest;
  let receiveExportRequest;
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
    if (request.pathname === "/api/app/recoveries") {
      const first = request.searchParams.get("projectRoot") === "E:/first/Same Name";
      return route.fulfill({ json: { ok: true, recoveries: [{
        id: "shared", operationLabel: first ? "Reminder A" : "Reminder B",
        status: "partial", reminderDismissed: !first && resolvedB,
      }] } });
    }
    if (request.pathname === "/api/app/recoveries/shared/resolve") {
      receiveResolveRequest(route);
      return;
    }
    if (request.pathname === "/api/app/recoveries/shared/incident-bundle") {
      receiveExportRequest(route);
      return;
    }
    return route.fulfill({ json: { ok: true, checkpoints: [], recoveries: [] } });
  });
  await page.setContent('<div id="root"></div>');
  await page.addScriptTag({ content: bundle.outputFiles[0].text });
  const [adjustmentRequest] = await Promise.all([
    page.waitForRequest(request => request.url().includes("/adjustment-checkpoints/")),
    page.evaluate(() => window.previewAdjustment("http://checkpoint-race.test", "face/a")),
  ]);
  assert.equal(adjustmentRequest.url(), "http://checkpoint-race.test/api/app/adjustment-checkpoints/face%2Fa/preview");
  const list = page.locator("[data-vrcforge-checkpoint-list]");
  const detail = page.locator("[data-vrcforge-checkpoint-detail]");
  assert.match(await list.innerText(), /Face\.mat[\s\S]*Body\.mat/);
  assert.equal(await list.getByRole("button", { name: /Automatic pre-restore backup/ }).count(), 1, "automatic restore backups need a localized list label");
  assert.match(await detail.innerText(), /Restore Preview/);
  const bodyCheckpoint = list.getByRole("button", { name: /Body\.mat/ });
  assert.doesNotMatch(await bodyCheckpoint.innerText(), /checkpoint-Body/);
  await bodyCheckpoint.getByText(/Body\.mat/).first().hover();
  const checkpointIdTooltip = page.getByRole("tooltip").getByText("checkpoint-Body", { exact: true });
  await checkpointIdTooltip.waitFor();
  await bodyCheckpoint.click();
  assert.equal(await bodyCheckpoint.getAttribute("aria-pressed"), "true");
  const previewText = await detail.innerText();
  assert.match(previewText, /Body\.mat[\s\S]*Files kept during undo because their post-write state could not be confirmed \(1\)[\s\S]*Assets\/Materials\/Body\.shader[\s\S]*Changed files \(1\)[\s\S]*Assets\/Materials\/Body\.mat/);
  assert.doesNotMatch(previewText, /A full restore replaces later edits/);
  assert.doesNotMatch(previewText, /Temporary\.txt|vrcforge_set_material_texture/);
  await detail.getByText("Working tree (1)", { exact: true }).click();
  assert.match(await detail.innerText(), /Temporary\.txt/);
  await list.getByRole("button", { name: /Face\.mat/ }).click();
  assert.match(await detail.innerText(), /A full restore replaces later edits/,
    "manual backup preview must warn that restoring can replace subsequent edits");
  await list.getByRole("button", { name: /Body\.mat/ }).click();
  assert.equal(await page.evaluate(() => window.restored), undefined);
  await detail.getByRole("button", { name: "Undo only this step", exact: true }).click();
  assert.equal(await page.evaluate(() => window.restored), "checkpoint-Body");
  await list.getByRole("button", { name: /Manage storage|checkpoint\.manageStorage/ }).click();
  assert.equal(await page.evaluate(() => window.managingStorage), true);
  await page.route("http://checkpoint.test/**", route => route.fulfill({json: {
    ok: true, status: "partial", partialRestore: true, what: "Fields restored.", why: "Order unknown.",
    next: {instruction: "Read the component list."}
  }}));
  await page.getByRole("button", {name: "Test partial restore"}).click();
  await page.getByText("The checkpoint was partially restored. Fields restored. Order unknown. Read the component list.", {exact: true}).waitFor();
  const recoveryArea = page.locator("#recovery");
  const recoveryBanner = recoveryArea.locator("[data-vrcforge-recovery-attention-banner]");
  await recoveryBanner.getByText("EarlierImport.zip", { exact: true }).waitFor({ timeout: 2_000 });
  assert.equal(await recoveryBanner.locator("time").getAttribute("datetime"), recovery.createdAt);
  assert.match(await recoveryBanner.innerText(), /Partial write/);
  assert.equal(await recoveryBanner.getByRole("button", { name: "Dismiss reminder", exact: true }).count(), 1);
  await recoveryBanner.getByText("Write details", { exact: true }).click();
  await recoveryBanner.getByText("Still unverified: Packages/BuiltIn/Example.cs", { exact: true }).waitFor();
  assert.doesNotMatch(await recoveryBanner.innerText(), /Assets\/NewScene.unity/);
  await recoveryBanner.getByRole("button", { name: "Recheck", exact: true }).click();
  const replyToFirstRecheck = await firstRecheckStarted;
  assert.equal(await recoveryBanner.getByRole("button", { name: "Checking…", exact: true }).isDisabled(), true);
  await replyToFirstRecheck();
  await recoveryBanner.getByRole("status").getByText("Some targets could not be verified.", { exact: true }).waitFor();
  await recoveryBanner.locator("details").getByText("Unity could not confirm the current scene.", { exact: true }).waitFor();
  assert.equal(await recoveryArea.locator("[data-vrcforge-checkpoint-detail]").count(), 0);
  assert.deepEqual(recheckRequests, ["POST"]);
  assert.deepEqual(recoveryRequests, []);
  await recoveryBanner.getByRole("button", { name: "Preview Restore", exact: true }).click();
  const recoveryDetails = recoveryArea.locator("[data-vrcforge-checkpoint-detail]");
  assert.equal(await recoveryArea.locator("[data-vrcforge-interrupted-writes]").count(), 0);
  assert.equal(await recoveryDetails.count(), 0);
  await page.evaluate(() => window.setCheckpointDevMode(true));
  await recoveryArea.locator("[data-vrcforge-interrupted-writes]").waitFor();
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
  assert.equal(await recoveryDetails.getByRole("button", { name: "Confirm Restore", exact: true }).count(), 1);
  await recoveryDetails.getByRole("button", { name: "Cancel", exact: true }).click();
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview"]);
  archive.restoreMode = "history";
  await recoveryArea.getByRole("button", { name: "Preview Restore", exact: true }).last().click();
  await impact.getByText("Will delete (2)", { exact: true }).waitFor();
  assert.deepEqual(recoveryRequests, ["preview", "preview", "preview", "preview"]);
  assert.match(await impact.innerText(), /A full restore replaces later edits.*deletes files/);
  await recoveryDetails.getByRole("button", { name: "Full restore", exact: true }).click();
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
  const scopedRecovery = page.locator("#scoped-recovery");
  const scopedBusy = page.locator("#scoped-busy");
  const scopedResolve = page.getByRole("button", { name: "Dismiss scoped reminder" });
  const startScopedDismissal = async () => {
    const [route] = await Promise.all([
      new Promise(resolve => { receiveResolveRequest = resolve; }),
      page.waitForRequest(request => request.url().endsWith("/shared/resolve")),
      scopedResolve.click(),
    ]);
    return route;
  };
  for (const lateResult of ["success", "failure"]) {
    resolvedB = false;
    await page.getByRole("button", { name: "Return to first checkpoint project" }).click();
    await page.getByText("Reminder A:false", { exact: true }).waitFor();
    const requestA = await startScopedDismissal();
    await page.evaluate(() => { window.resolveA = window.pendingResolve; });
    await page.getByRole("button", { name: "Switch checkpoint project" }).click();
    await page.getByText("Reminder B:false", { exact: true }).waitFor();
    const requestB = await startScopedDismissal();
    assert.equal(await scopedBusy.innerText(), "resolve:shared");
    await requestA.fulfill(lateResult === "success"
      ? { json: { ok: true, dismissed: true, recovery: { id: "shared", operationLabel: "Reminder A" } } }
      : { status: 500, json: { detail: "Late error from A" } });
    await page.evaluate(() => window.resolveA);
    assert.equal(await scopedRecovery.innerText(), "Reminder B:false");
    assert.equal(await scopedBusy.innerText(), "resolve:shared");
    assert.equal(await page.locator("#scoped-recovery-message").innerText(), "");
    assert.equal(await page.locator("#scoped-error").innerText(), "");
    resolvedB = true;
    await requestB.fulfill({ json: { ok: true, dismissed: true, recovery: { id: "shared", operationLabel: "Reminder B" } } });
    await page.evaluate(() => window.pendingResolve);
    assert.equal(await scopedRecovery.innerText(), "Reminder B:true");
    assert.equal(await scopedBusy.innerText(), "");
  }
  console.log("PASS late A reminder success or failure leaves B's reminder, error, and busy state untouched");
  await replayScopedRecoveryExports(page, () => new Promise(resolve => { receiveExportRequest = resolve; }));
  console.log("PASS late A export success, refusal or error leaves B's message, error and busy state untouched");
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
  async function checkPreviewRace(changeEndpoint) {
    const previewCalls = [];
    let releaseA;
    const firstPreview = new Promise(resolve => { releaseA = resolve; });
    const checkpoint = part => ({ id: "shared", ok: true, archiveFiles: ["Assets/" + part + ".mat"] });
    const handlePreview = route => {
      const url = new URL(route.request().url());
      if (route.request().method() === "POST") previewCalls.push(url.href);
      if (url.pathname === "/api/app/checkpoints/shared/preview") {
        if (previewCalls.length === 1) return releaseA(route);
        return route.fulfill({ json: { ok: true, checkpoint: checkpoint("B") } });
      }
      const part = url.hostname === "second.test" ? "B" : url.searchParams.get("projectRoot")?.split("/").pop();
      return route.fulfill({ json: { ok: true, checkpoints: url.pathname === "/api/app/checkpoints" ? [checkpoint(part)] : [],
        recoveries: [{ id: "notice", operationLabel: "Pending " + part, needsUserAttention: true }] } });
    };
    const pattern = /^http:\/\/(preview|second)\.test\//;
    await page.route(pattern, handlePreview);
    await page.setContent('<div id="root"></div>');
    await page.evaluate(change => window.mountPreviewRace(change), changeEndpoint);
    const race = page.locator("#preview-race");
    const rows = race.locator("[data-vrcforge-checkpoint-list]");
    await Promise.all([
      page.waitForRequest("http://preview.test/api/app/checkpoints/shared/preview", { timeout: 3000 }),
      rows.getByText(/A[.]mat/).click({ timeout: 3000 }),
    ]);
    const pendingA = await firstPreview;
    await race.getByText("Switch to B").click();
    await rows.getByText(/B[.]mat/).click({ timeout: 3000 });
    await pendingA.fulfill({ json: { ok: true, checkpoint: checkpoint("A") } });
    const heading = race.locator("[data-vrcforge-checkpoint-detail] h2").filter({ hasText: /[.]mat/ });
    await heading.waitFor({ timeout: 3000 });
    assert.match(await heading.innerText(), /B[.]mat/);
    const previewPath = "/api/app/checkpoints/shared/preview";
    assert.deepEqual(previewCalls, ["http://preview.test" + previewPath,
      (changeEndpoint ? "http://second.test" : "http://preview.test") + previewPath]);
    await race.getByText("Back to chat").click();
    await race.locator("[data-vrcforge-recovery-attention-banner]").getByText("Pending B").waitFor({ timeout: 3000 });
    await page.unroute(pattern, handlePreview);
  }
  await checkPreviewRace(false);
  await checkPreviewRace(true);
  console.log("PASS project and endpoint: delayed A preview stays out of B, preview only, B reminder survives in chat");

  // Verify scene_precision workspace preview, consumed badge, restore results, approval card, and execution notices.
  let sceneRestoreReply = {
    ok: true,
    status: "done",
    result: {
      ok: true,
      restored: true,
      strategy: "scene_precision",
      rollbackScope: "scene_in_memory",
      touchesDiskFiles: false,
      status: "rolled_back",
      revertedCount: 2,
      skippedCount: 0,
      skippedUserEdits: [],
      sceneSaveNotice: "改动在内存里，场景还没保存",
    },
  };
  let approvalExecReply = {
    ok: true,
    execution: {
      status: "done",
      result: {
        ok: true,
        restored: true,
        strategy: "scene_precision",
        rollbackScope: "scene_in_memory",
        status: "rolled_back_with_skips",
        revertedCount: 1,
        skippedCount: 1,
        skippedUserEdits: [{ target: "Avatar/Hat", reason: "field_modified_by_user" }],
      },
    },
  };
  await page.route("http://scene-undo.test/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/app/checkpoints") {
      return route.fulfill({
        json: {
          ok: true,
          checkpoints: [
            { id: "ckpt-scene-ready", targetTool: "vrcforge_rename_gameobject", strategy: "scene_precision", rollbackScope: "scene_in_memory", touchesDiskFiles: false, scenePath: "Assets/Main.unity", ok: true, status: "ready", createdAt: "2026-12-26T00:00:00Z" },
            { id: "ckpt-scene-used", targetTool: "vrcforge_apply_blendshapes", strategy: "scene_precision", rollbackScope: "scene_in_memory", touchesDiskFiles: false, scenePath: "Assets/Main.unity", ok: true, status: "consumed", consumedAt: "2026-12-26T00:01:00Z", createdAt: "2026-12-26T00:00:00Z" },
          ],
        },
      });
    }
    if (url.pathname === "/api/app/checkpoints/ckpt-scene-ready/preview") {
      return route.fulfill({
        json: {
          ok: true,
          strategy: "scene_precision",
          rollbackScope: "scene_in_memory",
          touchesDiskFiles: false,
          scenePath: "Assets/Main.unity",
          changedFiles: [],
          workingTreeStatus: [],
          note: "In-memory scene rollback only.",
          checkpoint: { id: "ckpt-scene-ready", targetTool: "vrcforge_rename_gameobject", strategy: "scene_precision", rollbackScope: "scene_in_memory", touchesDiskFiles: false, scenePath: "Assets/Main.unity", ok: true, status: "ready" },
        },
      });
    }
    if (url.pathname === "/api/app/checkpoints/ckpt-scene-ready/restore") {
      return route.fulfill({ json: sceneRestoreReply });
    }
    if (url.pathname === "/api/app/agent/approvals/apr-scene-1/approve" || url.pathname === "/api/app/agent/approvals/apr-scene-2/approve") {
      return route.fulfill({ json: approvalExecReply });
    }
    return route.fulfill({ json: { ok: true, checkpoints: [], recoveries: [] } });
  });
  await page.setContent('<div id="root"></div>');
  await page.evaluate(() => window.mountScenePrecision());
  const sceneSection = page.locator("#scene-precision-ui");
  await sceneSection.getByText("Used", { exact: true }).waitFor({ timeout: 3000 });
  await sceneSection.locator("[data-vrcforge-checkpoint-list] section button").first().click();
  const sceneDetail = sceneSection.locator("[data-vrcforge-checkpoint-detail]");
  await sceneDetail.getByText(/Restore the scene in memory without changing files on disk/).waitFor({ timeout: 3000 });
  assert.equal(await sceneDetail.getByText(/Changed files/).count(), 0);
  const pres = await page.evaluate(() => window.sceneApprovalPresentation);
  assert.match(pres.scene.rollback, /without changing disk files or creating a disk safety backup/);
  assert.doesNotMatch(pres.nonSceneTouchesFalse.rollback, /without changing disk files/);

  // 1. Reverted > 0, skipped == 0 -> sceneUndoCompleted, never promises disk safety backup
  await sceneDetail.getByRole("button", { name: "Undo only this step" }).click();
  await page.waitForFunction(() => document.querySelector("#scene-ckpt-msg")?.textContent?.includes("unsaved"));
  assert.doesNotMatch(await sceneSection.locator("#scene-ckpt-msg").innerText(), /Automatic pre-restore backup/);

  // 2. Reverted > 0, skipped > 0 -> shows both counts & skip reasons
  sceneRestoreReply = {
    ok: true,
    status: "done",
    result: {
      ok: true,
      restored: true,
      strategy: "scene_precision",
      rollbackScope: "scene_in_memory",
      status: "rolled_back_with_skips",
      revertedCount: 1,
      skippedCount: 2,
      skippedUserEdits: [{ target: "Avatar/Hat", reason: "field_modified_by_user" }],
    },
  };
  await sceneDetail.getByRole("button", { name: "Undo only this step" }).click();
  await page.waitForFunction(() => document.querySelector("#scene-ckpt-msg")?.textContent?.includes("field_modified_by_user"));
  const withSkipsText = await sceneSection.locator("#scene-ckpt-msg").innerText();
  assert.match(withSkipsText, /1.*2/);

  // 3. Reverted == 0, skipped > 0 -> scene_undo_changed_nothing (never restored, never snapshot lost)
  sceneRestoreReply = {
    ok: false,
    status: "failed",
    error: "No scene changes were undone (1 skipped: Avatar/Hat (field_modified_by_user)).",
    result: {
      ok: false,
      restored: false,
      strategy: "scene_precision",
      rollbackScope: "scene_in_memory",
      errorCode: "scene_undo_changed_nothing",
      revertedCount: 0,
      skippedCount: 1,
      skippedUserEdits: [{ target: "Avatar/Hat", reason: "field_modified_by_user" }],
      consumed: true,
    },
  };
  await sceneDetail.getByRole("button", { name: "Undo only this step" }).click();
  await page.waitForFunction(() => document.querySelector("#scene-ckpt-msg")?.textContent?.includes("No scene changes were undone"));
  const nothingText = await sceneSection.locator("#scene-ckpt-msg").innerText();
  assert.doesNotMatch(nothingText, /snapshot lost|Checkpoint restored/i);

  // 4. Approval execution notice for scene_precision rolled_back_with_skips & scene_undo_changed_nothing
  await sceneSection.getByRole("button", { name: "Approve scene restore" }).click();
  await page.waitForFunction(() => document.querySelector("#scene-approval-notice")?.textContent?.includes("field_modified_by_user"));
  assert.doesNotMatch(await sceneSection.locator("#scene-approval-notice").innerText(), /Automatic pre-restore backup/);
  approvalExecReply = {
    ok: true,
    execution: {
      status: "failed",
      error: "Unchanged and consumed.",
      result: {
        ok: false,
        restored: false,
        strategy: "scene_precision",
        rollbackScope: "scene_in_memory",
        errorCode: "scene_undo_changed_nothing",
        revertedCount: 0,
        skippedCount: 1,
        skippedUserEdits: [{ target: "Avatar/Hat", reason: "target_missing" }],
      },
    },
  };
  await sceneSection.getByRole("button", { name: "Approve scene restore" }).click();
  await page.waitForFunction(() => document.querySelector("#scene-approval-notice")?.textContent?.includes("Unchanged and consumed."));
  await page.unroute("http://scene-undo.test/**");
  console.log("PASS scene_precision workspace preview, consumed badge, restore outcomes, and approval execution notices");
} finally {
  await browser.close();
}
