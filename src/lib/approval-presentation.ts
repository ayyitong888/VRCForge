import type { TFunction } from "i18next";
import { isSceneInMemoryCheckpoint, type AgentApproval } from "./api";

export type ApprovalPresentation = {
  title: string;
  summary: string;
  notificationSummary: string;
  project: string;
  rollback: string;
  transactionPlan?: string;
  technicalDetails: Record<string, unknown>;
  importDetails?: string;
  historyWarning?: string;
  confirmationReason?: string;
  operationSkippedFiles?: string[];
};

export function presentApproval(approval: AgentApproval, t: TFunction): ApprovalPresentation {
  const argumentsValue = approval.arguments || approval.paramsSummary || {};
  const projectRoot =
    approval.projectRoot ||
    readString(argumentsValue, "projectRoot", "project_root") ||
    approval.preview?.workspaceRoot ||
    approval.preview?.cwd ||
    "";
  const project = pathLeaf(projectRoot) || t("approval.presentation.currentProject");

  let title: string;
  let summary: string;
  let notificationSummary: string;
  let rollback = t("approval.presentation.rollbackDepends");
  let transactionPlan: string | undefined;

  let importDetails: string | undefined;
  let historyWarning: string | undefined;
  let operationSkippedFiles: string[] | undefined;
  if (approval.targetTool === "vrcforge_execute_transaction") {
    title = t("approval.transaction.title");
    summary = t("approval.transaction.summary");
    notificationSummary = title;
    const checkpoint = approval.preview?.writeGroup?.checkpoint;
    transactionPlan = t(checkpoint === "full_project" ? "approval.transaction.full"
      : checkpoint === "exact_files" ? "approval.transaction.exact" : "approval.transaction.unknownPlan");
    rollback = t("approval.transaction.verify");
  } else if (approval.targetTool === "vrcforge_import_outfit_package") {
    title = t("approval.presentation.importTitle");
    notificationSummary = title;
    const facts = approval.preview?.importSummary;
    const paths = approval.preview?.plan?.expectedAssetPaths;
    const code = new Set(facts?.codePayloadPaths);
    const overwrites = new Set(facts?.overwriteFiles);
    const unknown = t("approval.presentation.importUnknown");
    summary = facts?.targetFolders && facts.fileCount !== undefined
      ? t("approval.presentation.importSummary", {
          folders: facts.targetFolders.join(", "),
          files: facts.fileCount,
          overwrite: facts.overwriteFiles ? overwrites.size : unknown,
          code: facts.codePayloadPaths ? code.size : unknown,
        })
      : t("approval.presentation.importIncomplete");
    if (approval.riskLevel) {
      summary += " " + t("shell.riskLevel", { level: approval.riskLevel });
    }
    if (facts?.existingDirectoryCount) {
      summary += " " + t("approval.presentation.importDirectories", { directories: facts.existingDirectoryCount });
    }
    const inventory = paths?.length
      ? [...new Set([...paths, ...overwrites])].map((path) => [
          overwrites.has(path) && t("approval.presentation.importOverwrite"),
          code.has(path) && t("approval.presentation.importCode"),
          path,
        ].filter(Boolean).join(" ")).join("\n")
      : t("approval.presentation.importIncomplete");
    const source = approval.preview?.plan?.source;
    const origin = [source?.path, source?.selectedUnityPackage].filter(Boolean).join(" → ");
    importDetails = origin ? `${t("workspace.sources")}  ${origin}\n\n${inventory}` : inventory;
  } else if (approval.targetTool === "vrcforge_apply_unity_desktop_input") {
    title = t("approval.presentation.unityDesktopInputTitle");
    summary = readString(approval.preview || {}, "summary") || approval.reason || title;
    notificationSummary = title;
    rollback = t("approval.presentation.rollbackAvailable");
  } else if (approval.targetTool === "vrcforge_capture_multi_screenshot") {
    title = t("approval.presentation.captureMultiTitle");
    summary = t("approval.presentation.captureMultiSummary");
    notificationSummary = t("approval.presentation.captureMultiNotificationSummary");
    rollback = t("approval.presentation.rollbackAvailable");
  } else if (approval.targetTool === "vrcforge_capture_screenshot") {
    title = t("approval.presentation.captureSingleTitle");
    summary = t("approval.presentation.captureSingleSummary");
    notificationSummary = t("approval.presentation.captureSingleNotificationSummary");
    rollback = t("approval.presentation.rollbackAvailable");
  } else if (approval.targetTool === "vrcforge_create_gameobject") {
    const name = readString(argumentsValue, "name") || t("approval.presentation.newObject");
    const parent =
      readString(argumentsValue, "parentPath", "parent_path") ||
      t("approval.presentation.sceneRoot");
    title = t("approval.presentation.createObjectTitle", { name });
    summary = t("approval.presentation.createObjectSummary", { parent });
    notificationSummary = t("approval.presentation.createObjectNotificationSummary");
    rollback = t("approval.presentation.rollbackAvailable");
  } else if (approval.targetTool === "vrcforge_restore_checkpoint") {
    const target = approval.preview?.checkpoint || approval.preview?.checkpointPreview?.checkpoint;
    const checkpoint =
      readString(argumentsValue, "checkpointId", "checkpoint_id") ||
      target?.id ||
      approval.checkpoint?.id ||
      t("approval.presentation.savedCheckpoint");
    const sceneInMemory = isSceneInMemoryCheckpoint(target, approval.preview)
      || isSceneInMemoryCheckpoint(target, approval.preview?.checkpointPreview);
    const restoreMode = argumentsValue.restoreMode ?? target?.restoreMode;
    const skippedFiles = (!sceneInMemory && restoreMode === "operation"
      ? approval.preview?.afterStateSkippedFiles || approval.preview?.checkpointPreview?.afterStateSkippedFiles || target?.afterStateSkippedFiles || []
      : [])
      .filter((path): path is string => typeof path === "string" && Boolean(path.trim()));
    if (!sceneInMemory && (restoreMode === "history" || (target?.manual === true && restoreMode !== "operation"))) {
      historyWarning = t("checkpoint.historyWarning");
    }
    title = t(sceneInMemory || restoreMode === "operation" ? "checkpoint.undoOperation"
      : historyWarning ? "checkpoint.restoreHistory" : "approval.presentation.restoreTitle");
    const scene = approval.preview?.scenePath || approval.preview?.checkpointPreview?.scenePath || target?.scenePath || "";
    summary = sceneInMemory
      ? [
          t("approval.presentation.restoreOperationSummary", { checkpoint }),
          t("checkpoint.recoveryInMemory", { scene }),
        ].filter(Boolean).join(" ")
      : [
          t(restoreMode === "operation" ? "approval.presentation.restoreOperationSummary" : "approval.presentation.restoreSummary", { checkpoint }),
          skippedFiles.length ? t("checkpoint.afterStateSkippedFiles", { files: skippedFiles.join(", ") }) : undefined,
        ].filter(Boolean).join(" ");
    if (!sceneInMemory && restoreMode === "operation" && skippedFiles.length) operationSkippedFiles = skippedFiles;
    notificationSummary = t(sceneInMemory || restoreMode === "operation" ? "checkpoint.undoOperationNotification" : "approval.presentation.restoreNotificationSummary");
    rollback = t(sceneInMemory ? "approval.presentation.restoreSceneInMemoryEffect" : "approval.presentation.restoreEffect");
  } else if (
    approval.targetTool === "vrcforge_edit_file" ||
    approval.targetTool === "vrcforge_write_file" ||
    approval.targetTool === "vrcforge_delete_path" ||
    approval.targetTool === "vrcforge_move_path" ||
    approval.targetTool === "vrcforge_apply_patch"
  ) {
    const actionKey =
      approval.targetTool === "vrcforge_edit_file"
        ? "edit"
        : approval.targetTool === "vrcforge_write_file"
          ? (readBoolean(argumentsValue, "overwrite") ? "overwrite" : "create")
          : approval.targetTool === "vrcforge_delete_path"
            ? "delete"
            : approval.targetTool === "vrcforge_move_path"
              ? "move"
              : "patch";
    const action = t(`approval.presentation.generalAction.${actionKey}`);
    const source = pathLeaf(readString(argumentsValue, "path", "source"));
    const destination = pathLeaf(readString(argumentsValue, "destination"));
    const target = [source, destination].filter(Boolean).join(" → ") || t("approval.presentation.generalFile");
    title = t("approval.presentation.generalTitle");
    summary = t("approval.presentation.generalSummary", { action, target });
    notificationSummary = t("approval.presentation.generalNotificationSummary", { action });
  } else if (approval.preview?.command) {
    title = t("approval.presentation.commandTitle");
    summary = t("approval.presentation.commandSummary", { project });
    notificationSummary = t("approval.presentation.commandNotificationSummary");
  } else {
    title = t("approval.presentation.genericTitle");
    summary = t("approval.presentation.genericSummary", { project });
    notificationSummary = t("approval.presentation.genericNotificationSummary");
  }

  const requested = avatarTarget(argumentsValue);
  const previewed = avatarTarget(approval.preview || {});
  if (requested) summary += " " + t("approval.presentation.requestedTarget", { target: requested });
  if (previewed && previewed !== requested) {
    summary += " " + t("approval.presentation.previewTarget", { target: previewed });
  }

  const checkpointPolicy = approval.taskContext?.checkpointUserPolicy;
  if (
    checkpointPolicy?.schema === "vrcforge.user_checkpoint_policy.v1" &&
    checkpointPolicy.status === "skipped_by_user" &&
    (checkpointPolicy.source === "user_message" ||
      checkpointPolicy.source === "external_user_instruction") &&
    typeof checkpointPolicy.sourceQuote === "string" &&
    checkpointPolicy.sourceQuote.trim()
  ) {
    rollback = t("approval.presentation.rollbackSkippedByUser", {
      sourceQuote: checkpointPolicy.sourceQuote,
    });
    if (transactionPlan) transactionPlan = rollback;
  }

  const confirmationReason = approval.status === "pending" && approval.targetTool !== "vrcforge_restore_checkpoint"
    ? approval.explicitApprovalReason : undefined;
  return {
    title,
    summary: [historyWarning, confirmationReason, summary].filter(Boolean).join(" "),
    confirmationReason,
    historyWarning,
    notificationSummary,
    project,
    rollback,
    transactionPlan,
    importDetails,
    operationSkippedFiles,
    technicalDetails: importDetails ? {} : compactRecord({
      toolId: approval.targetTool,
      arguments: approval.arguments,
      parameterSummary: approval.paramsSummary,
      command: approval.preview?.command,
      workingDirectory: approval.preview?.cwd,
      projectRoot,
      agentReason: approval.reason,
      riskLevel: approval.riskLevel,
      explicitApprovalReason: approval.explicitApprovalReason,
      preview: approval.preview,
    }),
  };
}

function avatarTarget(value: Record<string, unknown>): string {
  const path = readString(value, "avatarPath", "avatar_path", "animatorRootPath");
  if (!path) return "";
  return [readString(value, "scenePath", "sceneName"), path, readString(value, "globalObjectId")]
    .filter(Boolean).join(" · ");
}

function readBoolean(value: Record<string, unknown>, key: string): boolean {
  const candidate = value[key];
  return candidate === true || candidate === 1 || candidate === "true";
}

function readString(value: Record<string, unknown>, ...keys: string[]): string {
  for (const key of keys) {
    const candidate = value[key];
    if (typeof candidate === "string" && candidate.trim()) {
      return candidate.trim();
    }
  }
  return "";
}

function pathLeaf(value: string): string {
  const normalized = value.replace(/[\\/]+$/, "");
  return normalized.split(/[\\/]/).filter(Boolean).pop() || "";
}

function compactRecord(value: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(value).filter(([, item]) => item !== undefined && item !== ""));
}
