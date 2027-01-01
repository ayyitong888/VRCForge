import { runtimeSessionForCapture } from "../media/chat-resource-uri";
import type { AgentQuestion, ReviewedCapture } from "../../../lib/api/types";
import type { ConversationItem } from "../../../lib/chat-types";
import { normalizeTimelineCaptures } from "../../../lib/chat-streaming";
import { responseWithItemTimeline } from "../../../lib/chat-timeline-presentation";

export type QuestionCapturePreview = Pick<ReviewedCapture, "resourceUri" | "label" | "observation"> & {
  sessionId: string;
  clientTurnId?: string;
};

/**
 * Re-associate already-persisted capture previews with their owning Question.
 * Question records intentionally keep the runtime task seed private, so the
 * public projection uses the origin client turn and the existing timeline
 * capture resources.  No latest-image fallback is allowed here.
 */
export function capturePreviewsForQuestion(
  question: Pick<AgentQuestion, "originClientTurnId" | "sessionId" | "reviewedCaptures" | "reviewedVisualActionIds" | "reviewedActionIds" | "kind">,
  items: readonly ConversationItem[] = [],
): QuestionCapturePreview[] {
  const ownerTurn = String(question.originClientTurnId || "").trim();
  const questionSession = String(question.sessionId || "").trim();
  if (question.reviewedCaptures) {
    const previews = new Map<string, QuestionCapturePreview>();
    for (const capture of question.reviewedCaptures) {
      const uriSession = runtimeSessionForCapture(capture.resourceUri);
      const sessionId = String(capture.sessionId || questionSession).trim();
      const clientTurnId = String(capture.clientTurnId || ownerTurn).trim();
      if (!uriSession || !sessionId || uriSession !== sessionId || !clientTurnId) continue;
      if (!previews.has(capture.resourceUri)) previews.set(capture.resourceUri, { ...capture, sessionId, clientTurnId });
    }
    return [...previews.values()];
  }
  if (!ownerTurn) return [];
  const actions = question.reviewedVisualActionIds ?? question.reviewedActionIds;
  if ((actions && !actions.length) || question.kind === "decision") return [];
  const groups = new Map<string, Map<string, QuestionCapturePreview[]>>();
  for (const item of items) {
    if (item.type !== "agent" && item.type !== "streaming") continue;
    const clientTurnId = item.type === "agent" ? item.response.clientTurnId : item.clientTurnId;
    const sessionId = item.type === "agent" ? item.response.sessionId || item.response.session_id : "";
    if (clientTurnId !== ownerTurn || (questionSession && sessionId && questionSession !== sessionId)) continue;
    const timeline = item.type === "agent" ? responseWithItemTimeline(item).timeline : item.timeline;
    const batches = (timeline || []).filter(event => event.kind === "tool_result")
      .map(event => ({ action: event.payload?.actionId || "", captures: normalizeTimelineCaptures(event.payload?.captures), status: event.payload?.status }));
    if (item.type === "agent") {
      for (const step of item.response.steps || []) {
        const result = step.result as { captures?: unknown[] } | undefined;
        batches.push({ action: step.actionId || "", captures: normalizeTimelineCaptures(result?.captures || [result]), status: step.status });
      }
    }
    for (const { action, captures, status } of batches) {
      if (actions && !actions.includes(action)) continue;
      const frames: QuestionCapturePreview[] = [];
      for (const capture of captures) {
        const resourceUri = capture.preview.resourceUri;
        const captureSession = runtimeSessionForCapture(resourceUri);
        if (!captureSession || (sessionId && sessionId !== captureSession) || (questionSession && questionSession !== captureSession)) continue;
        frames.push({ resourceUri, label: capture.angle || "", sessionId: captureSession });
      }
      if (!frames.length && !(actions?.includes(action) && status === "failed")) continue;
      const occurrences = groups.get(action) || new Map<string, QuestionCapturePreview[]>();
      occurrences.set(JSON.stringify(frames.map(frame => frame.resourceUri)), frames);
      groups.set(action, occurrences);
    }
  }
  if (!actions && groups.size !== 1) return [];
  const previews = new Map<string, QuestionCapturePreview>();
  for (const occurrences of groups.values()) {
    if (occurrences.size !== 1) continue;
    for (const frames of occurrences.values()) {
      for (const frame of frames) previews.set(frame.resourceUri, frame);
    }
  }
  return [...previews.values()];
}
