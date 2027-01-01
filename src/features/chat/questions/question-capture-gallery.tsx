import type { QuestionReviewFacts } from "../../../lib/api/types";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { ChatCaptureThumbnail, ChatResourceImageContext } from "../media/chat-resource-image";
import { ChatImagePreview, type ChatImageSource } from "../media/chat-image-preview";
import type { ChatResourceImageScope } from "../media/load-chat-resource-image";
import type { QuestionCapturePreview } from "./capture-previews";

function CaptureCaption({ capture }: { capture: QuestionCapturePreview }) {
  const { t } = useTranslation();
  const source = capture.observation;
  if (!source) return null;
  const parts = [
    source.avatarPath + (source.avatarInstanceId != null ? " #" + source.avatarInstanceId : ""),
    capture.label,
    t("questionCard.visualCheckpoint.camera", { index: (source.sourceViewIndex ?? source.viewIndex) + 1 }),
    source.sampleRole && t(`questionCard.visualCheckpoint.${source.sampleRole}`),
    source.actualElapsedSeconds != null && source.actualElapsedSeconds.toFixed(2) + " s",
  ];
  return <p className="break-words px-1 py-0.5 text-xs text-muted-foreground">{parts.filter(Boolean).join(" · ")}</p>;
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
  const unavailable = [...new Set(unavailableCaptureIds.map(id => id.trim()).filter(Boolean))];
  if (!captures.length && !unavailable.length) return null;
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
            <ChatCaptureThumbnail uri={captures[0].resourceUri} alt={captures[0].label} className="h-[min(55vh,28rem)] min-h-48 w-full"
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
              <ChatCaptureThumbnail uri={capture.resourceUri} alt={capture.label} className="h-20 w-full" onOpen={setPreview} />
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
            <ChatCaptureThumbnail uri={capture.resourceUri} alt={capture.label} className="h-36"
              onOpen={setPreview} />
          </ChatResourceImageContext.Provider>
          <CaptureCaption capture={capture} />
        </div>
        ))}
      </div> : null}
      {reviewFacts && (reviewFacts.status || reviewFacts.observations?.some(state => state.transientFindings?.length)) ? <div className="mt-2 space-y-1 text-xs text-amber-700 dark:text-amber-400" role="status" data-review-facts>
        {reviewFacts.status === "clipping" && <p>{t("questionCard.visualCheckpoint.clipping")}</p>}
        {reviewFacts.temporaryHidden && <p>{t("questionCard.visualCheckpoint.hidden")}</p>}
        {reviewFacts.changedSinceCapture && <p>{t("questionCard.visualCheckpoint.stale")}</p>}
        {reviewFacts.predatesFeedback && <p>{t("questionCard.visualCheckpoint.predatesFeedback")}</p>}
        {reviewFacts.diagnostic && <p>{t("questionCard.visualCheckpoint.diagnostic")}</p>}
        {reviewFacts.incomplete && <p>{t("questionCard.visualCheckpoint.incomplete")}</p>}
        {reviewFacts.observations?.map((state, index) => <div key={index}>
          {state.confirmedFindings.map((finding, i) => <p key={i}>
            {state.avatarPath} · {finding.region} · {t("questionCard.visualCheckpoint.protrusions", { count: finding.confirmedProtrudingCount })}
          </p>)}
          {state.transientFindings?.map((finding, i) => <p key={i}>
            {state.avatarPath} · {finding.region} · {t("questionCard.visualCheckpoint.transient", {
              samples: finding.sampleIndices.join(", "), count: finding.confirmedProtrudingCount,
            })}
          </p>)}
          {state.unreadTaskIndices.length > 0 && <p>{t("questionCard.visualCheckpoint.unread", { tasks: state.unreadTaskIndices.join(", ") })}</p>}
          {state.uncoveredRegions.length > 0 && <p>{t("questionCard.visualCheckpoint.uncovered", { regions: state.uncoveredRegions.join(", ") })}</p>}
        </div>)}
        <p>{t("questionCard.visualCheckpoint.preference")}</p>
      </div> : null}
      {unavailable.length ? <p className="mt-1 text-xs text-muted-foreground" role="status" data-question-capture-unavailable>
        {t("chat.imageUnavailable")}: {unavailable.join(", ")}
      </p> : null}
    </div>
    {preview ? <ChatImagePreview {...preview} onClose={() => setPreview(null)} /> : null}
  </>;
}
