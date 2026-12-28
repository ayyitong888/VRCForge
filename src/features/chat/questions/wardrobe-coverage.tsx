import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { WardrobeCoverage, WardrobeCoverageCapture, WardrobeCoverageSlot } from "../../../lib/api";
import type { ChatResourceImageScope } from "../media/load-chat-resource-image";
import type { QuestionCapturePreview } from "./capture-previews";
import { QuestionCaptureGallery } from "./question-capture-gallery";

export function WardrobeCoverageNotice({ notice }: { notice?: string }) {
  const value = notice?.trim();
  return value ? <p className="mb-3 rounded-lg border border-primary/25 bg-primary/[0.06] px-3 py-2 text-sm text-foreground"
    data-wardrobe-coverage-notice role="status">{value}</p> : null;
}

function capturePreview(capture: WardrobeCoverageCapture, fallbackSessionId: string): QuestionCapturePreview | undefined {
  const sessionId = String(capture.sessionId || fallbackSessionId).trim();
  const clientTurnId = String(capture.clientTurnId || "").trim();
  if (!capture.resourceUri || !sessionId || !clientTurnId) return undefined;
  return { resourceUri: capture.resourceUri, label: capture.label, sessionId, clientTurnId };
}

function SlotCoverage({ slot, context }: { slot: WardrobeCoverageSlot; context?: ChatResourceImageScope | null }) {
  const { t } = useTranslation();
  const captures = slot.captures.flatMap(capture => {
    const preview = capturePreview(capture, context?.sessionId || "");
    return preview ? [preview] : [];
  });
  const viewLabels = slot.viewCoverage.map(view => t(`questionCard.visualCheckpoint.coverage.views.${view}`, view));
  return <section className="min-w-0 border-t border-border/70 py-2.5 first:border-t-0 first:pt-0 last:pb-0"
    data-wardrobe-coverage-slot={slot.name}>
    <div className="flex min-w-0 items-baseline gap-2">
      <h4 className="min-w-0 flex-1 truncate text-sm font-medium text-foreground">{slot.name}</h4>
      <span className="shrink-0 text-xs tabular-nums text-muted-foreground">{slot.value}</span>
    </div>
    <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
      <span data-wardrobe-coverage-gm={slot.gmVerified ? "verified" : "missing"}>
        {t(slot.gmVerified ? "questionCard.visualCheckpoint.coverage.gmVerified" : "questionCard.visualCheckpoint.coverage.gmMissing")}
      </span>
      <span data-wardrobe-coverage-mesh={slot.meshChecked ? "checked" : "missing"}>
        {t(slot.meshChecked ? "questionCard.visualCheckpoint.coverage.meshChecked" : "questionCard.visualCheckpoint.coverage.meshMissing")}
      </span>
      {slot.stale ? <span className="text-destructive" data-wardrobe-coverage-stale>
        {t("questionCard.visualCheckpoint.coverage.stale")}
      </span> : null}
      {viewLabels.length ? <span data-wardrobe-coverage-views>{t("questionCard.visualCheckpoint.coverage.viewsLabel", { views: viewLabels.join("、") })}</span> : null}
    </div>
    {captures.length ? <QuestionCaptureGallery captures={captures} context={context} /> : (
      <p className="mt-2 flex h-16 items-center justify-center rounded-md border border-border bg-muted/30 px-2 text-center text-xs text-muted-foreground"
        data-wardrobe-coverage-no-capture role="status">
        {t("questionCard.visualCheckpoint.coverage.noModifiedCapture")}
      </p>
    )}
  </section>;
}

export function WardrobeCoverageEvidence({ coverage, context, extraCaptures = [], unavailableCaptureIds = [] }: {
  coverage: WardrobeCoverage;
  context?: ChatResourceImageScope | null;
  extraCaptures?: WardrobeCoverageCapture[];
  unavailableCaptureIds?: string[];
}) {
  const { t } = useTranslation();
  const knownUris = new Set(coverage.slots.flatMap(slot => slot.captures.map(capture => capture.resourceUri)));
  const extra = extraCaptures.flatMap(capture => {
    if (knownUris.has(capture.resourceUri)) return [];
    const preview = capturePreview(capture, context?.sessionId || "");
    if (!preview) return [];
    knownUris.add(capture.resourceUri);
    return [preview];
  });
  return <div className="grid gap-2" data-wardrobe-coverage-evidence>
    <div className="rounded-lg border border-border bg-muted/20 px-3 py-2">
      {coverage.slots.map((slot, index) => <SlotCoverage key={`${slot.parameterName}:${index}`} slot={slot} context={context} />)}
    </div>
    {extra.length ? <div className="min-w-0" data-wardrobe-coverage-extra>
      <p className="mb-1 text-xs text-muted-foreground">{t("questionCard.visualCheckpoint.coverage.additionalCaptures")}</p>
      <QuestionCaptureGallery captures={extra} context={context} unavailableCaptureIds={unavailableCaptureIds} />
    </div> : unavailableCaptureIds.length ? <QuestionCaptureGallery captures={[]} context={context}
      unavailableCaptureIds={unavailableCaptureIds} /> : null}
  </div>;
}

export function WardrobeCoverageReviewButton({ onRequestReview }: { onRequestReview: () => Promise<boolean> }) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const busyRef = useRef(false);
  const submit = async () => {
    if (busyRef.current || submitted) return;
    busyRef.current = true;
    setBusy(true);
    let accepted = false;
    try {
      accepted = await onRequestReview();
    } finally {
      busyRef.current = false;
      setBusy(false);
      if (accepted) setSubmitted(true);
    }
  };
  return <button type="button" className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50"
    onClick={() => void submit()} disabled={busy || submitted} data-wardrobe-coverage-review>
    {submitted ? t("questionCard.visualCheckpoint.coverage.reviewRequested") : t("questionCard.visualCheckpoint.coverage.requestReview")}
  </button>;
}
