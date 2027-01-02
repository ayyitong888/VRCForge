import type { QuestionReviewFacts } from "../../../lib/api/types";
import type { TFunction } from "i18next";
import { useContext, useState } from "react";
import { useTranslation } from "react-i18next";
import { ToolDiagnosticsContext } from "../../../components/chat/chat-tool-detail";
import { ChatCaptureThumbnail, ChatResourceImageContext } from "../media/chat-resource-image";
import { ChatImagePreview, type ChatImageSource } from "../media/chat-image-preview";
import type { ChatResourceImageScope } from "../media/load-chat-resource-image";
import type { QuestionCapturePreview } from "./capture-previews";

function captureLabel(label: string, t: TFunction) {
  return t(`questionCard.visualCheckpoint.capture.${label.trim().toLowerCase()}`, label);
}

function CaptureCaption({ capture }: { capture: QuestionCapturePreview }) {
  const { t } = useTranslation();
  const source = capture.observation;
  if (!source) return null;
  const parts = [
    source.avatarPath?.split(/[\\/]/).filter(Boolean).pop(),
    captureLabel(capture.label, t),
    t("questionCard.visualCheckpoint.camera", { index: (source.sourceViewIndex ?? source.viewIndex) + 1 }),
    source.sampleRole && t(`questionCard.visualCheckpoint.${source.sampleRole}`, ""),
  ].filter(Boolean);
  return <p className="break-words px-1 py-0.5 text-xs text-muted-foreground" data-question-capture-caption>{parts.join(" · ")}</p>;
}

export function QuestionCaptureGallery({ captures, context, unavailableCaptureIds = [], historyQuestionId, featured = false, reviewFacts }: {
  reviewFacts?: QuestionReviewFacts;
  captures: QuestionCapturePreview[];
  context?: ChatResourceImageScope | null;
  unavailableCaptureIds?: string[];
  historyQuestionId?: string;
  featured?: boolean;
}) {
  const [preview, setPreview] = useState<ChatImageSource | null>(null);
  const { t } = useTranslation();
  const developerOptionsEnabled = useContext(ToolDiagnosticsContext);
  const unavailable = [...new Set(unavailableCaptureIds.map(id => id.trim()).filter(Boolean))];
  if (!captures.length && !unavailable.length) return null;
  const reminders = reviewFacts ? [
    reviewFacts.temporaryHidden && t("questionCard.visualCheckpoint.hidden"),
    reviewFacts.changedSinceCapture && t("questionCard.visualCheckpoint.stale"),
    reviewFacts.status === "clipping" && t("questionCard.visualCheckpoint.clipping"),
  ].filter(Boolean) : [];
  return <>
    <div className="mt-2.5 mb-0" data-question-capture-previews={captures.length ? "" : undefined}
      data-question-history-captures={historyQuestionId}>
      {captures.length ? featured ? <div className="grid gap-2">
        <div className="min-w-0 overflow-hidden rounded-lg border border-border bg-muted/20" data-question-capture-featured>
          <ChatResourceImageContext.Provider value={context ? {
            ...context,
            sessionId: captures[0].sessionId,
            clientTurnId: captures[0].clientTurnId || context.clientTurnId,
          } : null}>
            <ChatCaptureThumbnail uri={captures[0].resourceUri} alt={captureLabel(captures[0].label, t)} className="h-[min(55vh,28rem)] min-h-48 w-full"
              onOpen={setPreview} />
          </ChatResourceImageContext.Provider>
          <CaptureCaption capture={captures[0]} />
        </div>
        {captures.length > 1 ? <div className="flex gap-2 overflow-x-auto pb-1" aria-label={t("questionCard.visualCheckpoint.additionalCaptures")}>
          {captures.slice(1).map(capture => <div key={capture.resourceUri} className="w-24 shrink-0 overflow-hidden rounded-md border border-border bg-muted/20">
            <ChatResourceImageContext.Provider value={context ? {
              ...context,
              sessionId: capture.sessionId,
              clientTurnId: capture.clientTurnId || context.clientTurnId,
            } : null}>
              <ChatCaptureThumbnail uri={capture.resourceUri} alt={captureLabel(capture.label, t)} className="h-20 w-full" onOpen={setPreview} />
            </ChatResourceImageContext.Provider>
            <CaptureCaption capture={capture} />
          </div>)}
        </div> : null}
      </div> : <div className="flex gap-2 overflow-x-auto">
        {captures.map(capture => (
        <div key={capture.resourceUri} className="w-40 shrink-0">
          <ChatResourceImageContext.Provider value={context ? {
            ...context,
            sessionId: capture.sessionId,
            clientTurnId: capture.clientTurnId || context.clientTurnId,
          } : null}>
            <ChatCaptureThumbnail uri={capture.resourceUri} alt={captureLabel(capture.label, t)} className="h-36"
              onOpen={setPreview} />
          </ChatResourceImageContext.Provider>
          <CaptureCaption capture={capture} />
        </div>
        ))}
      </div> : null}
      {reminders.length ? <p className="mt-2 text-xs text-amber-700 dark:text-amber-400" role="status" data-review-facts>{reminders.join(" · ")}</p> : null}
      {developerOptionsEnabled && (reviewFacts || captures.some(capture => capture.observation)) ? <details
        className="mt-2 text-xs text-muted-foreground" data-question-review-diagnostics>
        <summary className="cursor-pointer">{t("questionCard.visualCheckpoint.diagnosticsDetails")}</summary>
        {reviewFacts?.predatesFeedback && <p>{t("questionCard.visualCheckpoint.predatesFeedback")}</p>}
        {reviewFacts?.diagnostic && <p>{t("questionCard.visualCheckpoint.diagnostic")}</p>}
        {reviewFacts?.incomplete && <p>{t("questionCard.visualCheckpoint.incomplete")}</p>}
        {reviewFacts && <p>{t("questionCard.visualCheckpoint.preference")}</p>}
        <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words select-text">{JSON.stringify({
          reviewFacts, captures: captures.map(({ label, observation }) => ({ label, observation })),
        }, null, 2)}</pre>
      </details> : null}
      {unavailable.length ? <p className="mt-1 text-xs text-muted-foreground" role="status" data-question-capture-unavailable>
        {t("chat.imageUnavailable")}: {unavailable.join(", ")}
      </p> : null}
    </div>
    {preview ? <ChatImagePreview {...preview} onClose={() => setPreview(null)} /> : null}
  </>;
}
