import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { fetchChatToolDetail, type AgentShellResult, type ChatToolDetailRef } from "../../lib/api";
import { Button } from "../ui/button";
import { chatRunErrorKey, isToolDirectoryInvocation, runtimeToolDisplayNameKey, type TimelineInvocation } from "../../lib/chat-timeline-presentation";
import { AlertTriangle, Check, CircleStop, ExternalLink } from "lucide-react";
import i18n from "../../i18n";

import { asOutfitInspectionResult, OutfitInspectionEvidence } from "../subagents/sub-agent-inspection-report";
import { asDirectoryResult, DirectoryToolResult } from "./directory-tool-result";
import { ChatLinkTitlesContext } from "../../lib/chat-deep-link";
import { formatPayload } from "../../lib/conversation-utils";
import { asRecord } from "../../lib/runtime-parsing";
import { formatLocalMessageTime } from "../../lib/message-time";
import { cn } from "../../lib/utils";
import { DataLine } from "../ui/data-line";
import { OutputBlock } from "../ui/output-block";

export const OUTFIT_INSPECTION_TOOL = "vrcforge_inspect_outfit_package";
export const ToolDiagnosticsContext = createContext(false);
export const ChatToolEndpoint = createContext("");

const CONVERSATION_JUMP_TOOLS = ["vrcforge_send_message", "vrcforge_followup_task", "vrcforge_create_conversation"];

function resultChatId(value: unknown): string {
  if (!value || typeof value !== "object") return "";
  const record = value as { chatId?: unknown; result?: { chatId?: unknown } };
  return (typeof record.chatId === "string" ? record.chatId.trim() : "")
    || (typeof record.result?.chatId === "string" ? record.result.chatId.trim() : "");
}

export function ToolInput({ value }: { value?: unknown }) {
  if (value === undefined) return null;
  return <pre className="app-scrollbar max-h-[208px] overflow-auto whitespace-pre-wrap break-words select-text">{formatPayload(value)}</pre>;
}

export function ToolInvocationOutput({ invocation, detail, input, failureBody, onOpenChatById }: {
  invocation: TimelineInvocation; detail: unknown; input?: unknown; failureBody?: ReactNode;
  onOpenChatById?: (chatId: string) => void;
}) {
  const jumpChatId = onOpenChatById && CONVERSATION_JUMP_TOOLS.some(name => invocation.label.includes(name))
    ? resultChatId(detail) : "";
  return <>
    {input !== undefined && (isToolDirectoryInvocation(invocation.label) ? <ToolDiagnostics value={input} />
      : <ToolInput value={input} />)}
    <InvocationDetailCard invocation={invocation} detail={detail} failureBody={failureBody} />
    {jumpChatId && <button type="button" className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:underline"
      data-open-conversation={jumpChatId} onClick={() => onOpenChatById?.(jumpChatId)}>
      <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />{i18n.t("chat.openConversation")}
    </button>}
  </>;
}

export function LoadedInvocationOutput({ invocation, locator, onOpenChatById }: {
  invocation: TimelineInvocation;
  locator: ChatToolDetailRef;
  onOpenChatById?: (chatId: string) => void;
}) {
  return <ChatToolDetail key={JSON.stringify(locator)} locator={locator} status={invocation.status}>
    {step => <ToolInvocationOutput invocation={invocation} detail={step.result ?? step}
      failureBody={<FailureReceipt step={step} summary={invocation.summary} />}
      input={step.arguments ?? step.input ?? step.params ?? step.paramsSummary} onOpenChatById={onOpenChatById} />}
  </ChatToolDetail>;
}

/** Mounted only inside an expanded invocation. Closing it also drops the parsed step. */
export function ChatToolDetail({ locator, status, children }: {
  locator: ChatToolDetailRef;
  status: string;
  children: (step: Record<string, unknown>) => ReactNode;
}) {
  const endpoint = useContext(ChatToolEndpoint);
  const { t } = useTranslation();
  const [attempt, retry] = useState(0);
  const [result, setResult] = useState<Record<string, unknown> | null>();
  // A new status can complete a previously opened in-flight tool.
  const { sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId } = locator;
  useEffect(() => {
    const request = new AbortController();
    setResult(undefined);
    void fetchChatToolDetail(endpoint, { sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId }, request.signal)
      .then(detail => { if (!request.signal.aborted) setResult(detail.ok ? detail.step : null); })
      .catch(() => { if (!request.signal.aborted) setResult(null); });
    return () => request.abort();
  }, [endpoint, sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId, status, attempt]);
  if (result === undefined) return <span role="status">{t("common.loading")}</span>;
  if (result === null) return <div role="status">{t("common.unavailable")} <Button type="button" variant="ghost" onClick={() => retry(value => value + 1)}>{t("doctor.retry")}</Button></div>;
  return <>{children(result)}</>;
}

// Transport envelopes belong in diagnostics. Keep ordinary tool receipts visible.
function isHttpDiagnostic(text: string) {
  return /^\s*(?:HTTP\s+[45]\d{2}\b|[45]\d{2}:\s*[{[])/i.test(text);
}

function FailureReceipt({ step, summary }: { step: Record<string, unknown>; summary: string }) {
  const result = asRecord(step.result);
  const error = step.error ?? result?.error;
  const lines = [step.summary || summary, step.errorCode, result?.errorCode, step.what, result?.what,
    step.why, result?.why, error, asRecord(error)?.message, result?.message, step.result];
  if (!asAgentShellResult(step.result ?? step)) lines.push(step.stdout, step.stderr, result?.stdout, result?.stderr);
  return <>{[...new Set(lines.filter((line): line is string => typeof line === "string" && !!line.trim() && !isHttpDiagnostic(line)))]
    .map((line, index) => <p key={index} className="whitespace-pre-wrap break-words">{line}</p>)}</>;
}

export function outcomeLabel(invocation: TimelineInvocation): string {
  if (invocation.recoveredBy) return i18n.t("agent.timeline.recovered");
  switch (invocation.status.toLowerCase()) {
    case "not_executed": return i18n.t("skillStatus.notExecuted");
    case "denied": case "rejected": return i18n.t("agent.timeline.denied");
    case "partial": return i18n.t("agent.timeline.partial");
    case "unknown": return i18n.t("agent.timeline.unknown");
    case "rollback_failed": return i18n.t("agent.timeline.rollbackFailed");
    case "rolled_back": return i18n.t("agent.timeline.rolledBack");
    case "failed": case "error": return i18n.t("skillStatus.failed");
    case "blocked": return i18n.t("subagent.statusPaused");
    case "pending": return i18n.t("chat.runtimeTerminal.operationAwaitingResult");
    case "interrupted": return i18n.t("subagent.statusInterrupted");
    case "prepared": return i18n.t("chat.runtimePhase.preparing");
    case "started": case "running": return i18n.t("subagent.statusRunningOne");
    default: return "";
  }
}

function InvocationDetailCard({ invocation, detail, failureBody }: {
  invocation: TimelineInvocation; detail?: unknown; failureBody?: ReactNode;
}) {
  const normalizedStatus = invocation.status.toLowerCase();
  const danger = ["failed", "error", "denied", "not_executed", "partial", "unknown", "rollback_failed"].includes(normalizedStatus);
  const running = ["started", "running", "pending", "awaiting_approval"].includes(normalizedStatus);
  const stoppedLabel = normalizedStatus === "interrupted" ? i18n.t("subagent.statusInterrupted")
    : ["cancelled", "canceled"].includes(normalizedStatus) ? i18n.t("subagent.statusCancelled")
    : normalizedStatus === "rejected" ? i18n.t("agent.rejected") : "";
  const succeeded = ["ok", "done", "empty", "truncated", "completed", "success", "succeeded", "applied", "executed"].includes(normalizedStatus);
  const shellOutput = danger ? asAgentShellResult(detail) : undefined;
  const detailValue = detail ?? invocation.summary;
  const internalControl = isToolDirectoryInvocation(invocation.label);
  const pendingResult = normalizedStatus === "pending" && invocation.kind === "tool";
  const titleInPlainLanguage = runtimeToolDisplayNameKey(invocation.label);
  const inspection = invocation.label === OUTFIT_INSPECTION_TOOL
    ? asOutfitInspectionResult(detail) : null;
  const directory = invocation.label === "vrcforge_list_directory" || invocation.label === "list_directory"
    ? asDirectoryResult(detail) : null;
  const title = directory ? i18n.t("agent.timeline.listDirectory") : invocation.kind === "command"
    ? "Shell"
    : invocation.kind === "file_edit"
      ? "File edit"
      : invocation.kind === "subagent"
        ? "Sub-agent"
        : "Tool";
  const result = asRecord(detail);
  const truncated = normalizedStatus === "truncated" || result?.truncated === true
    || result?.stdoutTruncated === true || result?.stderrTruncated === true;
  const status = danger ? outcomeLabel({ ...invocation, recoveredBy: undefined })
    : normalizedStatus === "prepared" ? i18n.t("chat.runtimePhase.preparing") : stoppedLabel || (running
      ? pendingResult ? i18n.t("chat.runtimeTerminal.operationAwaitingResult") : invocation.status
      : succeeded ? i18n.t("step.done") : invocation.status);
  return (
    <div
      data-agent-invocation-output-card
      className="min-w-0 overflow-hidden rounded-lg border border-border bg-muted/70"
    >
      <div className="px-2 pb-1 pt-1.5 text-chat-detail leading-5 text-muted-foreground">{title}</div>
      <div className="app-scrollbar max-h-[208px] overflow-auto overscroll-contain px-2 py-2 font-mono text-chat-detail leading-5 text-muted-foreground select-text">
        {(!directory || danger) && !titleInPlainLanguage
          ? <div className="whitespace-pre-wrap break-words">{invocation.label}</div> : null}
        {danger ? (
          <>
            {failureBody ?? (!isHttpDiagnostic(invocation.summary)
              ? <p className="whitespace-pre-wrap break-words">{invocation.summary}</p> : null)}
            <ToolFailure kind={shellOutput || invocation.kind === "command" ? "shell" : invocation.kind === "file_edit" ? "write" : "skill"}
              diagnostic={detailValue} tool={invocation.label} />
            {shellOutput?.stdout ? <OutputBlock label={i18n.t("shell.output")} value={shellOutput.stdout} /> : null}
            {shellOutput?.stderr ? <OutputBlock label={i18n.t("shell.errorOutput")} value={shellOutput.stderr} danger /> : null}
          </>
        ) : pendingResult ? (
          <>
            <p className="whitespace-normal font-sans">{i18n.t("chat.runtimeTerminal.operationAwaitingResult")}</p>
            <ToolDiagnostics value={detailValue} />
          </>
        ) : internalControl ? <ToolDiagnostics value={detailValue} /> : directory ? (
          <>
            <DirectoryToolResult result={invocation.pagination ? { ...directory, hasMore: false } : directory} />
            <ToolDiagnostics value={detail} />
          </>
        ) : inspection ? (
          <div className="mt-3 font-sans">
            <OutfitInspectionEvidence inspection={inspection} />
            <ToolDiagnostics value={detail} />
          </div>
        ) : <pre className="mt-3 whitespace-pre">{detail !== undefined ? formatPayload(detail)
          : invocation.summary || (invocation.kind === "command" ? `$ ${invocation.label}` : "-")}</pre>}
      </div>
      <div
        className={cn(
          "flex items-center justify-end gap-1.5 px-2 py-1.5 text-chat-detail leading-5",
          danger ? "text-destructive" : running ? "text-warning" : "text-muted-foreground",
        )}
      >
        {danger ? <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" /> : stoppedLabel ? <CircleStop className="h-3.5 w-3.5" aria-hidden="true" /> : succeeded ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : null}
        {truncated ? <span>{i18n.t("agent.timeline.toolResultTruncated")}</span> : null}
        <span>{status}</span>
      </div>
    </div>
  );
}

export function ToolDiagnostics({ value }: { value?: unknown }) {
  const enabled = useContext(ToolDiagnosticsContext);
  if (!enabled || value == null || value === "") return null;
  return <details data-chat-tool-diagnostics className="text-xs">
    <summary className="cursor-pointer">{i18n.t("chat.toolFailure.diagnostics")}</summary>
    <pre className="whitespace-pre-wrap break-words">{formatPayload(value)}</pre>
  </details>;
}

export function ToolFailure({ kind, diagnostic, tool }: { kind: "shell" | "vision" | "skill" | "write"; diagnostic?: unknown; tool?: string }) {
  const record = diagnostic && typeof diagnostic === "object" ? diagnostic as { errorCode?: unknown; code?: unknown } : undefined;
  const code = record?.errorCode ?? record?.code;
  const fallback = i18n.t(`chat.toolFailure.${tool === "vrcforge_read_conversation" ? "conversationHistory" : kind}`);
  const explanation = typeof code === "string" ? i18n.t(chatRunErrorKey(code), { defaultValue: fallback }) : fallback;
  return <>
    <p className="my-2 whitespace-normal font-sans">{explanation}</p>
    <UnityWriteOwnerDetails receipt={diagnostic} />
    <ToolDiagnostics value={diagnostic} />
  </>;
}

function UnityWriteOwnerDetails({ receipt }: { receipt: unknown }) {
  const titles = useContext(ChatLinkTitlesContext);
  const result = asRecord(receipt);
  const cause = asRecord(result?.cause);
  const owner = asRecord(result?.writeOwner) ?? asRecord(asRecord(result?.editorState)?.writeOwner)
    ?? asRecord(cause?.writeOwner) ?? asRecord(asRecord(cause?.editorState)?.writeOwner);
  if (!owner) return null;
  const t = i18n.t;
  const unknown = t("chat.unityWriteOwner.unknown");
  const value = (entry: unknown) => typeof entry === "string" && entry ? entry : undefined;
  const chatId = value(owner.chatId);
  const tool = value(owner.tool);
  const displayKey = tool && runtimeToolDisplayNameKey(tool);
  const label = displayKey ? t(displayKey) : tool?.replace(/^vrcforge_(?:unity_)?/, "").replace(/_/g, " ") || unknown;
  return <div data-unity-write-owner className="space-y-1 font-sans">
    <p>{t("chat.unityWriteOwner.heading")}</p>
    <DataLine label={t("chat.unityWriteOwner.chat")} value={(chatId && (titles?.get(chatId) || chatId)) || value(owner.sessionId) || unknown} />
    <DataLine label={t("chat.unityWriteOwner.turn")} value={value(owner.turnId) ?? unknown} />
    <DataLine label={t("chat.unityWriteOwner.operation")} value={label} />
    <DataLine label={t("chat.unityWriteOwner.since")} value={formatLocalMessageTime(value(owner.startedAt), i18n.resolvedLanguage) || unknown} />
  </div>;
}

export function asAgentShellResult(value: unknown): AgentShellResult | undefined {
  if (!value || typeof value !== "object") {
    return undefined;
  }
  const candidate = value as Partial<AgentShellResult>;
  return typeof candidate.ok === "boolean"
    && typeof candidate.command === "string"
    && typeof candidate.exitCode === "number"
    && typeof candidate.durationSeconds === "number"
    && typeof candidate.stdout === "string"
    && typeof candidate.stderr === "string"
    ? candidate as AgentShellResult
    : undefined;
}
