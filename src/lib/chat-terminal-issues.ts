import type { AgentRuntimeResponse, RuntimeBusinessIssue, RuntimeBusinessStatus } from "./api/types";
import { asRecord } from "./runtime-parsing";

export type RuntimePresentationTranslator = (key: string, values?: { code: number } | { completed?: string; remaining: string }) => string;

/** Keep public explanations intact. A raw diagnostic or old response envelope only supplies the HTTP status. */
export function legacyHttpStatus(value: unknown, source: "summary" | "diagnostic" = "diagnostic"): string {
  const match = typeof value === "string" && /^\s*(HTTP\s+)?([45]\d{2})\b\s*:?\s*([<{[])?/i.exec(value);
  if (!match) return "";
  const [, prefix, status, body] = match;
  return body || (prefix && source === "diagnostic") ? `HTTP ${status}` : "";
}

export function toolOutcomeKey(status?: string): string | undefined {
  switch (status?.toLowerCase()) {
    case "not_executed": return "skillStatus.notExecuted";
    case "denied": case "rejected": return "agent.timeline.denied";
    case "partial": return "agent.timeline.partial";
    case "unknown": return "agent.timeline.unknown";
    case "rollback_failed": return "agent.timeline.rollbackFailed";
    case "rolled_back": return "agent.timeline.rolledBack";
    case "failed": case "error": return "skillStatus.failed";
    case "blocked": return "subagent.statusPaused";
  }
}

export function correctedActionId(receipt: { correctionForActionId?: string; status?: string }): string | undefined {
  return ["ok", "done", "completed", "executed"].includes(receipt.status || "") ? receipt.correctionForActionId : undefined;
}

/** Resolve an old failure against its own result, never the last tool in the turn. */
function legacyToolIssue(response: AgentRuntimeResponse, message?: string): RuntimeBusinessIssue | undefined {
  const results = (response.timeline ?? []).flatMap(event =>
    event.kind === "tool_result" && event.payload ? [event.payload] : []);
  const steps = (response.steps ?? []).filter(step => !("historical" in step && step.historical));
  const corrected = new Set(results.map(correctedActionId).filter(Boolean));
  const matchesNotice = (row: RuntimeBusinessIssue & { actionId?: string }) =>
    row.tool && toolOutcomeKey(row.status) && !corrected.has(row.actionId) && (!message || row.summary === message);
  const timelineMatches = results.filter(matchesNotice);
  const matches = timelineMatches.length ? timelineMatches : steps.filter(matchesNotice);
  if (matches.length !== 1) return;
  const match = matches[0];
  const { actionId, tool, status, summary } = match;
  const paired = actionId && steps.filter(step => step.actionId === actionId && step.tool === tool);
  const result = asRecord("result" in match ? match.result : paired && paired.length === 1 ? paired[0].result : undefined);
  const code = result?.errorCode ?? result?.code;
  return { tool, status, code: typeof code === "string" ? code : undefined, summary: legacyHttpStatus(summary, "summary") || summary,
    exitCode: typeof result?.exitCode === "number" ? result.exitCode : undefined };
}

export function terminalIssueText(response: AgentRuntimeResponse, status: RuntimeBusinessStatus, t: RuntimePresentationTranslator): string {
  const failed = status.code === "tool_failed" || status.blockerReason === "tool_failed";
  const issues = status.issues?.length ? status.issues : failed
    ? [legacyToolIssue(response, status.code === "tool_failed" ? status.message : undefined)] : [];
  const lines: string[] = [];
  if (status.code === "native_incomplete_reply_limit") {
    if (status.blockerReason === "missing_acceptance_receipt") {
      const checks = issues.flatMap(issue => [issue?.title, issue?.summary]).filter(Boolean);
      const completed = status.completedWork;
      if (!checks.length && !completed) return t("chat.runtimeTerminal.incompleteAcceptance");
      const remaining = [...new Set(checks)].join(" · ") || t("chat.runtimeTerminal.finalResult");
      return t(completed ? "chat.runtimeTerminal.completedWithGap" : "chat.runtimeTerminal.pendingConfirmation",
        { completed, remaining });
    }
    lines.push(t(status.blockerReason === "unresolved_write" ? "chat.runtimeTerminal.incompleteWrite"
      : status.blockerReason === "visual_review_pending" ? "chat.runtimeTerminal.incompleteReview"
      : status.blockerReason === "tool_failed" ? "chat.runtimeTerminal.incompleteTool"
      : "chat.runtimeTerminal.incompleteReplyLimit"));
  }
  for (const issue of issues) {
    if (!issue) continue;
    const key = toolOutcomeKey(issue.status);
    const outcome = key ? t(key) : issue.status === "missing" ? t("chat.runtimeTerminal.missingCheck")
      : issue.status === "pending" ? t("approval.pending") : !issue.status && failed ? t("skillStatus.failed") : issue.status;
    const exit = typeof issue.exitCode === "number" ? t("shell.exitCode", { code: issue.exitCode }) : "";
    const facts = [issue.title, issue.tool, outcome, issue.code, issue.summary?.includes(exit) ? "" : exit, issue.summary]
      .filter(Boolean);
    if (facts.length) lines.push([...new Set(facts)].join(" · "));
  }
  if (!lines.length) lines.push(t("chat.toolFailure.skill"));
  if (failed && status.next?.tool) lines.push([t("chat.toolFailure.nextTool"), status.next.tool].join(" · "));
  return lines.join("\n");
}
