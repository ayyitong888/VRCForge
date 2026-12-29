import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relativePath) => readFile(path.join(root, relativePath), "utf8");
const presentationPath = path.join(root, "src/lib/approval-presentation.ts");
const presentationOutput = (await build({
  entryPoints: [presentationPath], bundle: true, write: false, format: "esm",
})).outputFiles[0].contents;
const { presentApproval } = await import(
  `data:text/javascript;base64,${Buffer.from(presentationOutput).toString("base64")}`
);

const translate = (key, options) =>
  options ? `${key}:${Object.values(options).join("|")}` : key;
const avatarApproval = presentApproval({
  targetTool: "vrcforge_write_animation_curve", status: "pending",
  arguments: { animatorRootPath: "Parent/Item", scenePath: "Assets/Room.unity" },
  preview: { avatarPath: "Parent/item", scenePath: "Assets/Room.unity" },
}, translate);
assert.match(avatarApproval.summary, /Assets\/Room.unity.*Parent\/Item/);
assert.match(avatarApproval.summary, /Parent\/item/);
assert.doesNotMatch(avatarApproval.notificationSummary, /Parent\//);
const restore = { id: "restore", targetTool: "vrcforge_restore_checkpoint", status: "pending" };
for (const mode of [
  { arguments: { checkpointId: "saved", restoreMode: "history" } },
  { paramsSummary: { checkpointId: "saved", restoreMode: "history" } },
  { preview: { checkpoint: { id: "saved", restoreMode: "history" } } },
]) {
  const card = presentApproval({ ...restore, ...mode, explicitApprovalReason: "Approval required." }, translate);
  assert.equal(card.title, "checkpoint.restoreHistory");
  assert.equal(card.historyWarning, "checkpoint.historyWarning");
  assert.ok(card.summary.startsWith("checkpoint.historyWarning "));
  assert.match(card.summary, /restoreSummary:saved/);
  assert.doesNotMatch(card.summary, /Approval required\./);
  assert.equal(card.technicalDetails.explicitApprovalReason, "Approval required.");
}
const undo = presentApproval({ ...restore, arguments: { checkpointId: "saved", restoreMode: "operation" } }, translate);
assert.equal(undo.historyWarning, undefined);
assert.equal(undo.title, "checkpoint.undoOperation");
assert.equal(undo.summary, "approval.presentation.restoreOperationSummary:saved");
assert.equal(undo.notificationSummary, "checkpoint.undoOperationNotification");
const checkpointReason = "Checkpoint restore always requires manual user approval outside the approved task's exact recovery scope.";
const undoWithSystemReason = presentApproval({
  ...restore,
  arguments: { checkpointId: "saved", restoreMode: "operation" },
  explicitApprovalReason: checkpointReason,
}, translate);
assert.equal(undoWithSystemReason.summary, "approval.presentation.restoreOperationSummary:saved");
assert.equal(undoWithSystemReason.technicalDetails.explicitApprovalReason, checkpointReason);
const undoWithSkippedFiles = presentApproval({
  ...restore,
  preview: { checkpoint: { id: "saved", restoreMode: "operation", afterStateSkippedFiles: ["Assets/A.cs", "Assets/B.prefab"] } },
}, translate);
assert.equal(undoWithSkippedFiles.summary,
  "approval.presentation.restoreOperationSummary:saved checkpoint.afterStateSkippedFiles:Assets/A.cs, Assets/B.prefab");
assert.deepEqual(undoWithSkippedFiles.operationSkippedFiles, ["Assets/A.cs", "Assets/B.prefab"]);
const historyWithSkippedFiles = presentApproval({
  ...restore,
  preview: { checkpoint: { id: "saved", restoreMode: "history", afterStateSkippedFiles: ["Assets/A.cs"] } },
}, translate);
assert.equal(historyWithSkippedFiles.operationSkippedFiles, undefined, "history restore must not show operation skip paths");
assert.equal(historyWithSkippedFiles.historyWarning, "checkpoint.historyWarning");
const manualBackup = presentApproval({
  ...restore,
  preview: { checkpoint: { id: "manual", manual: true } },
  explicitApprovalReason: checkpointReason,
}, translate);
assert.equal(manualBackup.historyWarning, "checkpoint.historyWarning", "manual backup approval must warn about later edits");
assert.doesNotMatch(manualBackup.summary, /Checkpoint restore always requires/);
assert.equal(manualBackup.technicalDetails.explicitApprovalReason, checkpointReason);
const importPaths = ["Assets/Dress", "Assets/Dress/Editor.cs", "Assets/Dress/Body.mat"];
const importCard = presentApproval({
  id: "import", status: "pending", targetTool: "vrcforge_import_outfit_package",
  preview: {
    importSummary: { targetFolders: ["Assets/Dress"], fileCount: 2, codePayloadPaths: [importPaths[1]],
      overwriteFiles: [importPaths[1], importPaths[2] + ".meta"] },
    plan: { expectedAssetPaths: importPaths, source: { path: "Dress.zip", selectedUnityPackage: "Product/Dress.unitypackage" } },
  },
}, translate);
assert.equal(importCard.summary, "approval.presentation.importSummary:Assets/Dress|2|2|1");
assert.equal(importCard.notificationSummary, "approval.presentation.importTitle");
assert.deepEqual(importCard.importDetails.split("\n"), [
  "workspace.sources  Dress.zip → Product/Dress.unitypackage", "",
  "Assets/Dress", "approval.presentation.importOverwrite approval.presentation.importCode Assets/Dress/Editor.cs",
  "Assets/Dress/Body.mat", "approval.presentation.importOverwrite Assets/Dress/Body.mat.meta",
]);

const multi = presentApproval(
  { id: "approval-multi", status: "pending", targetTool: "vrcforge_capture_multi_screenshot" },
  translate,
);
const single = presentApproval(
  { id: "approval-single", status: "pending", targetTool: "vrcforge_capture_screenshot" },
  translate,
);

assert.equal(multi.title, "approval.presentation.captureMultiTitle");
assert.equal(multi.summary, "approval.presentation.captureMultiSummary");
assert.equal(multi.notificationSummary, "approval.presentation.captureMultiNotificationSummary");
assert.equal(single.title, "approval.presentation.captureSingleTitle");
assert.equal(single.summary, "approval.presentation.captureSingleSummary");
assert.equal(single.notificationSummary, "approval.presentation.captureSingleNotificationSummary");

const checkpointQuote = "本轮上述修改不用检查点，继续并保存";
const skippedCheckpoint = presentApproval(
  {
    id: "approval-checkpoint-skipped",
    status: "pending",
    targetTool: "vrcforge_write_file",
    taskContext: {
      checkpointUserPolicy: {
        schema: "vrcforge.user_checkpoint_policy.v1",
        status: "skipped_by_user",
        source: "user_message",
        sourceQuote: checkpointQuote,
      },
    },
  },
  translate,
);
assert.equal(
  skippedCheckpoint.rollback,
  `approval.presentation.rollbackSkippedByUser:${checkpointQuote}`,
  "the approval rollback row must show the explicit no-checkpoint warning and source quote",
);
const externalSkippedCheckpoint = presentApproval(
  {
    id: "approval-external-checkpoint-skipped",
    status: "pending",
    targetTool: "external_mcp_write",
    taskContext: {
      checkpointUserPolicy: {
        schema: "vrcforge.user_checkpoint_policy.v1",
        status: "skipped_by_user",
        source: "external_user_instruction",
        sourceQuote: "Skip this MCP checkpoint for this approved action",
      },
    },
  },
  translate,
);
assert.equal(
  externalSkippedCheckpoint.rollback,
  "approval.presentation.rollbackSkippedByUser:Skip this MCP checkpoint for this approved action",
);
const ordinaryApproval = presentApproval(
  { id: "approval-normal", status: "pending", targetTool: "vrcforge_write_file" },
  translate,
);
assert.equal(ordinaryApproval.rollback, "approval.presentation.rollbackDepends");
const fallbackReason = "Automatic approval review could not obtain a valid decision.";
const fallback = presentApproval(
  { id: "pending", status: "pending", targetTool: "vrcforge_write_file", explicitApprovalReason: fallbackReason },
  translate,
);
assert.equal(fallback.summary, `${fallbackReason} ${ordinaryApproval.summary}`);
assert.equal(fallback.notificationSummary, ordinaryApproval.notificationSummary);
const invalidCheckpointPolicy = presentApproval(
  {
    id: "approval-invalid-checkpoint-policy",
    status: "pending",
    targetTool: "vrcforge_write_file",
    taskContext: { checkpointUserPolicy: { schema: "other", sourceQuote: checkpointQuote } },
  },
  translate,
);
assert.equal(invalidCheckpointPolicy.rollback, "approval.presentation.rollbackDepends");

const secretMarker = "SENSITIVE_INPUT_SENTINEL";
const general = presentApproval(
  {
    id: "approval-general-delete",
    status: "pending",
    targetTool: "vrcforge_delete_path",
    arguments: { path: "C:/General Project/old-note.txt" },
  },
  translate,
);
assert.equal(general.title, "approval.presentation.generalTitle");
assert.equal(general.summary, "approval.presentation.generalSummary:approval.presentation.generalAction.delete|old-note.txt");
assert.equal(
  general.notificationSummary,
  "approval.presentation.generalNotificationSummary:approval.presentation.generalAction.delete",
);
assert.equal(general.notificationSummary.includes("C:/General Project"), false);

const sensitiveCases = [
  {
    expected: "approval.presentation.createObjectNotificationSummary",
    approval: {
      id: "approval-create",
      status: "pending",
      targetTool: "vrcforge_create_gameobject",
      arguments: { name: secretMarker, parentPath: `/Hierarchy/${secretMarker}` },
      reason: secretMarker,
    },
  },
  {
    expected: "approval.presentation.restoreNotificationSummary",
    approval: {
      id: "approval-restore",
      status: "pending",
      targetTool: "vrcforge_restore_checkpoint",
      arguments: { checkpointId: secretMarker },
    },
  },
  {
    expected: "approval.presentation.commandNotificationSummary",
    approval: {
      id: "approval-command",
      status: "pending",
      preview: { command: `run ${secretMarker}`, cwd: `C:/private/${secretMarker}` },
    },
  },
  {
    expected: "approval.presentation.genericNotificationSummary",
    approval: {
      id: "approval-generic",
      status: "pending",
      targetTool: "vrcforge_unknown_write",
      projectRoot: `C:/private/${secretMarker}`,
      taskContext: { objective: secretMarker },
    },
  },
];

for (const { approval, expected } of sensitiveCases) {
  const presentation = presentApproval(approval, translate);
  assert.equal(presentation.notificationSummary, expected);
  assert.equal(presentation.notificationSummary.includes(secretMarker), false);
}

const app = await read("src/features/attention/use-approval-notifications.ts");
assert.match(
  app,
  /notificationBody",\s*\{\s*summary:\s*presentation\.notificationSummary\s*\}/,
  "the native approval notification must include the bounded user-facing action summary",
);
assert.doesNotMatch(
  app,
  /notificationBody",\s*\{[^}]*technicalDetails/,
  "native notifications must not expose raw approval details",
);

for (const locale of ["en-US", "zh-CN", "zh-TW", "ja-JP"]) {
  const messages = JSON.parse(await read(`src/locales/${locale}.json`));
  assert.match(messages.approval.notificationBody, /\{\{summary\}\}/);
  assert.ok(messages.approval.presentation.captureMultiTitle);
  assert.ok(messages.approval.presentation.captureMultiSummary);
  assert.ok(messages.approval.presentation.captureSingleTitle);
  assert.ok(messages.approval.presentation.captureSingleSummary);
  assert.ok(messages.approval.presentation.generalTitle);
  assert.ok(messages.approval.presentation.generalNotificationSummary);
  assert.ok(messages.approval.presentation.rollbackSkippedByUser.includes("{{sourceQuote}}"));
  assert.ok(messages.approval.presentation.restoreOperationSummary.includes("{{checkpoint}}"));
  assert.ok(messages.checkpoint.undoCanBeUndone);
  assert.ok(messages.checkpoint.operation.restore_checkpoint);
}
assert.equal(
  JSON.parse(await read("src/locales/zh-CN.json")).approval.presentation.rollbackSkippedByUser,
  "本次无还原点（用户声明引用）：{{sourceQuote}}",
);

console.log("approval notification summary UI contract: ok");
