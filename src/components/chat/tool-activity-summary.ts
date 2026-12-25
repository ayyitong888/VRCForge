import {
  Bot, Boxes, Camera, Eye, FileText, FolderInput, FolderOpen, Globe, History, Images, ListChecks,
  MessageCircleQuestion, Monitor, Package, Pencil, RotateCw, ScanSearch, Search, ShieldCheck, TerminalSquare, Trash2, Wrench,
} from "lucide-react";
import i18n from "../../i18n";
import { toolOperationDisplayKey, type TimelineInvocation } from "../../lib/chat-timeline-presentation";

export const activityIcons = {
  edit: Pencil, read: FileText, search: Search, list: FolderOpen, command: TerminalSquare, web: Globe,
  inspect: ScanSearch, image: Images, capture: Camera, vision: Eye, desktop: Monitor, progress: ListChecks,
  question: MessageCircleQuestion, history: History, tools: Boxes, tool: Wrench, subagent: Bot,
  delete: Trash2, move: FolderInput, build: Package, approval: ShieldCheck, retry: RotateCw,
};
export type ActivityIcon = keyof typeof activityIcons;
type Action = Pick<TimelineInvocation, "label" | "kind" | "commandTitle">;
type Call = { invocation: TimelineInvocation; detail: unknown };

// A heading describes the work in a stable order. Expanded receipts keep their original order.
const categories = {
  editFile: "edit", modifyScene: "edit", inspectScene: "inspect", readFile: "read",
  searchText: "search", listDirectory: "list", runCommand: "command", webSearch: "web", webRead: "web",
} as const;
type Category = keyof typeof categories;

const operationIcons: Record<string, ActivityIcon> = {
  ...categories,
  viewImage: "image", captureScene: "capture", visualAudit: "vision", desktopAction: "desktop",
  deletePath: "delete", movePath: "move", updateProgress: "progress", askUser: "question",
  refreshAssets: "retry", scanWardrobe: "inspect", readSkill: "read",
  readHistory: "history", discoverTools: "tools", runSubagent: "subagent",
  "chat.toolDirectoryActivity": "tools", "chat.conversationHistoryActivity": "history", "chat.localBuildTestActivity": "build",
};

function operation(invocation: Action) {
  if (invocation.commandTitle) return "runCommand";
  const key = toolOperationDisplayKey(invocation.label, invocation.kind)?.replace(/^agent\.timeline\./, "");
  if (key === "writeFile" || key === "applyPatch") return "editFile";
  if (key === "findFiles") return "searchText";
  return key;
}

export function activityIcon(invocation: Action): ActivityIcon {
  return operationIcons[operation(invocation) ?? ""] ?? "tool";
}

function fileActivity(calls: Call[], editing: boolean) {
  // A displayed basename is not an identity. Two directories can contain the same name.
  const files = new Set<string | number>();
  for (const { invocation, detail } of calls) {
    const path = detail && typeof detail === "object" && "path" in detail ? detail.path : undefined;
    const target = invocation.fileTargetId ?? (typeof path === "string" && path ? path.replace(/\\/g, "/") : undefined);
    if (target === undefined) {
      if (calls.length === 1) return i18n.t(editing ? "agent.timeline.editFile" : "agent.timeline.readFile");
      return i18n.t(editing ? "agent.timeline.fileEditCount" : "agent.timeline.fileReadCount", { count: calls.length });
    }
    files.add(target);
  }
  return i18n.t(editing ? "agent.timeline.editFiles" : "agent.timeline.readFiles", { count: files.size });
}

export function summarizeMultipleTools(calls: Call[]) {
  const grouped = new Map<string, Call[]>();
  const internal = new Set<string>();
  let hasUnknown = false;
  for (const call of calls) {
    const key = operation(call.invocation);
    if (!key) {
      hasUnknown = true;
      continue;
    }
    if (["chat.toolDirectoryActivity", "discoverTools", "updateProgress", "readHistory"].includes(key)) {
      internal.add(key);
      continue;
    }
    const category = grouped.get(key);
    if (category) category.push(call);
    else grouped.set(key, [call]);
  }
  const parts: string[] = [];
  let icon: ActivityIcon = "tool";
  for (const key of Object.keys(categories) as Category[]) {
    const group = grouped.get(key);
    if (!group) continue;
    grouped.delete(key);
    if (!parts.length) icon = categories[key];
    const count = group.length;
    switch (key) {
      case "editFile": case "readFile": parts.push(fileActivity(group, key === "editFile")); break;
      case "runCommand": parts.push(i18n.t("agent.timeline.runCommands", { count })); break;
      default: parts.push(i18n.t(`agent.timeline.${key}Count`, { count }));
    }
  }
  for (const [key, group] of grouped) {
    if (!parts.length) icon = operationIcons[key] ?? "tool";
    const operation = i18n.t(key.startsWith("chat.") ? key : `agent.timeline.${key}`);
    parts.push(group.length === 1 ? operation : i18n.t("agent.timeline.otherCount", { operation, count: group.length }));
  }
  if (!parts.length && internal.size === 1 && !hasUnknown) {
    const [key] = internal;
    icon = operationIcons[key];
    parts.push(i18n.t(key.startsWith("chat.") ? key : `agent.timeline.${key}`));
  }
  if (!parts.length) parts.push(i18n.t("agent.timeline.callTools", { count: calls.length }));
  const title = parts.map((part, i) => i ? part.replace(/^[A-Z](?=[a-z])/, s => s.toLowerCase()) : part)
    .join(i18n.t("agent.timeline.activitySeparator"));
  return { icon, title };
}
