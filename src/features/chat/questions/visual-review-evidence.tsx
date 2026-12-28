import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { VisualReview } from "../../../lib/api/types";
import type { ChatResourceImageScope } from "../media/load-chat-resource-image";
import { QuestionCaptureGallery } from "./question-capture-gallery";
import type { QuestionCapturePreview } from "./capture-previews";

export function VisualReviewEvidence({ visualReview, captures, context, unavailableCaptureIds = [], historyQuestionId, onRequestFollowup }: {
  visualReview?: VisualReview;
  captures: QuestionCapturePreview[];
  context?: ChatResourceImageScope | null;
  unavailableCaptureIds?: string[];
  historyQuestionId?: string;
  onRequestFollowup?: (message: string) => void | Promise<unknown>;
}) {
  const { t } = useTranslation();
  const [selectedGroup, setSelectedGroup] = useState<number | null>(null);
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  const sendingRef = useRef(false);
  const groups = visualReview?.groups || [];
  const groupsWithCaptures = groups.map((group, index) => ({
    group,
    index,
    captures: captures.filter(capture => group.captures.some(item => item.resourceUri === capture.resourceUri)),
  })).filter(entry => entry.captures.length > 0);
  const firstReferencedGroup = groupsWithCaptures.reduce((best, entry) => {
    const position = captures.findIndex(capture => entry.captures.some(item => item.resourceUri === capture.resourceUri));
    return position < best.position ? { index: entry.index, position } : best;
  }, { index: groupsWithCaptures[0]?.index ?? 0, position: Number.POSITIVE_INFINITY }).index;
  const selected = (selectedGroup === null ? undefined : groupsWithCaptures.find(entry => entry.index === selectedGroup))
    || groupsWithCaptures.find(entry => entry.index === firstReferencedGroup)
    || groupsWithCaptures[0];

  const groupedUris = new Set(groups.flatMap(group => group.captures.map(capture => capture.resourceUri)));
  const ungroupedCaptures = captures.filter(capture => !groupedUris.has(capture.resourceUri));
  const hasAnyPhoto = captures.length > 0;
  const pendingLabels = groups.map(group => group.label).filter(Boolean);
  const followup = visualReview?.followup;
  const hasFollowup = Boolean(followup?.trim());
  const showPendingSummary = !hasAnyPhoto && pendingLabels.length > 0;
  const showNotice = !showPendingSummary && Boolean(visualReview?.notice?.trim());
  const hasDetails = groups.some(group => group.label || group.details?.length) || Boolean(!hasAnyPhoto && visualReview?.notice?.trim());
  const requestFollowup = async () => {
    if (!hasFollowup || !followup || !onRequestFollowup || sendingRef.current || sent) return;
    sendingRef.current = true;
    setSending(true);
    try {
      if (await onRequestFollowup(followup) === true) setSent(true);
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };
  if (!visualReview && !captures.length && !unavailableCaptureIds.length) return null;

  return <div className="grid gap-2" data-visual-review-evidence={historyQuestionId || ""}>
    {showNotice || showPendingSummary || (hasFollowup && onRequestFollowup) ? <div className="flex min-w-0 items-center gap-2 rounded-md border border-amber-500/30 bg-amber-500/5 px-2 py-1.5 text-xs" data-visual-review-notice>
      <span className="shrink-0" aria-hidden="true">⚠</span>
      <span className="min-w-0 flex-1 line-clamp-2">
        {showPendingSummary ? t("questionCard.visualReview.pendingGroups", { groups: pendingLabels.join(" · ") }) : visualReview?.notice}
      </span>
      {hasFollowup && onRequestFollowup ? <button type="button" className="shrink-0 rounded-md border border-border bg-background px-2 py-1 font-medium hover:bg-muted disabled:opacity-50"
        data-visual-review-followup disabled={sending || sent} onClick={() => void requestFollowup()}>
        {sent ? t("questionCard.visualReview.reviewRequested") : t("questionCard.visualReview.requestReview")}
      </button> : null}
    </div> : null}
    {groupsWithCaptures.length > 1 ? <div className="flex flex-wrap gap-1" role="tablist" aria-label={t("questionCard.visualReview.groupsLabel")} data-visual-review-groups>
      {groupsWithCaptures.map(entry => <button key={`${entry.index}:${entry.group.label}`} type="button" role="tab"
        aria-selected={selected?.index === entry.index} className="rounded-md border border-border px-2.5 py-1 text-xs aria-selected:bg-muted aria-selected:font-medium"
        onClick={() => setSelectedGroup(entry.index)}>{entry.group.label}</button>)}
    </div> : null}
    {selected ? <QuestionCaptureGallery captures={selected.captures} context={context} historyQuestionId={historyQuestionId} featured /> : null}
    {ungroupedCaptures.length ? <QuestionCaptureGallery captures={ungroupedCaptures} context={context} historyQuestionId={historyQuestionId} featured /> : null}
    {unavailableCaptureIds.length ? <QuestionCaptureGallery captures={[]} context={context} unavailableCaptureIds={unavailableCaptureIds} historyQuestionId={historyQuestionId} /> : null}
    {hasDetails ? <details className="rounded-md border border-border/60 px-2.5 py-1.5 text-xs" data-visual-review-details>
      <summary className="cursor-pointer text-muted-foreground">{t("common.expand")}</summary>
      <div className="mt-2 grid gap-2">
        {groups.map((group, index) => <div key={`${index}:${group.label}`} className="grid gap-1">
          {group.label ? <strong className="font-medium">{group.label}</strong> : null}
          {group.details?.map((detail, detailIndex) => <p key={detailIndex} className="text-muted-foreground">{detail}</p>)}
        </div>)}
        {!hasAnyPhoto && visualReview?.notice?.trim() ? <p className="text-muted-foreground">{visualReview.notice}</p> : null}
      </div>
    </details> : null}
  </div>;
}
