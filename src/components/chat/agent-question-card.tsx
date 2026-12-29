import { Check, ChevronLeft, ChevronRight, Hand, HelpCircle, Pencil, X } from "lucide-react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { AgentQuestion, UserActionSummary } from "../../lib/api";
import { cn, formatCount } from "../../lib/utils";
import { questionContinuationDisplay } from "../../hooks/use-runtime-turn-continuation";
import { ChatMarkdown } from "./chat-markdown";
import { ChatResourceImageContext, ReviewImageDisplayContext } from "../../features/chat/media/chat-resource-image";
import type { ChatResourceImageScope } from "../../features/chat/media/load-chat-resource-image";
import type { QuestionCapturePreview } from "../../features/chat/questions/capture-previews";
import { VisualReviewEvidence } from "../../features/chat/questions/visual-review-evidence";
import { stripVisualReviewNotice } from "../../lib/visual-review";

export function isManualActionQuestion(question: AgentQuestion): boolean {
  return question.sourceTool === "call_user" && question.kind !== "visual_checkpoint";
}

export function UserActionSummaryDetails({ summary }: { summary: UserActionSummary }) {
  const { t } = useTranslation();
  return <dl className="grid gap-2.5 px-2" data-user-action-summary>
    {(["completedWork", "userAction", "afterUserAction"] as const).map((field) => (
      <div key={field} className="min-w-0">
        <dt className="text-xs font-medium text-muted-foreground">{t(`questionCard.actionSummary.${field}`)}</dt>
        <dd className="break-words text-sm text-foreground" data-chat-quote-content><ChatMarkdown text={summary[field]} /></dd>
      </div>
    ))}
  </dl>;
}

export function AgentQuestionCard({
  questions,
  inlineAction = false,
  reveal,
  onAnswerQuestion,
  onDismissQuestion,
  onVisibilityChange,
  onStopContinuation,
  onReplyInChat,
  capturePreviewsForQuestion,
  resourceImageContextForQuestion,
}: {
  questions: AgentQuestion[];
  inlineAction?: boolean;
  reveal?: { questionId: string };
  onAnswerQuestion: (questionId: string, optionId: string, value: string, displayedCaptureUris?: string[]) => void | Promise<void>;
  onDismissQuestion: (questionId: string) => void;
  onVisibilityChange?: (visible: boolean) => void;
  onStopContinuation?: (question: AgentQuestion) => void | Promise<void>;
  /** Focus the shared composer; the owner should retain this question id and send text/attachments through the normal composer path. */
  onReplyInChat?: (questionId: string) => void;
  capturePreviewsForQuestion?: (question: AgentQuestion) => QuestionCapturePreview[];
  resourceImageContextForQuestion?: (question: AgentQuestion) => ChatResourceImageScope | undefined;
}) {
  const { t } = useTranslation();
  const [locallySettlingQuestion, setLocallySettlingQuestion] = useState("");
  const pendingQuestions = useMemo(
    () => questions.filter((question) => (question.status || "pending").toLowerCase() === "pending"
      && locallySettlingQuestion !== `${question.questionId}:${question.questionFeedbackRevision ?? 0}`),
    [questions, locallySettlingQuestion],
  );
  const [index, setIndex] = useState(0);
  const [customValues, setCustomValues] = useState<Record<string, string>>({});
  const [adjustingQuestionId, setAdjustingQuestionId] = useState("");
  const [busyChoice, setBusyChoice] = useState("");
  const submittingRef = useRef(false);
  const cardRef = useRef<HTMLElement>(null);
  const [questionErrors, setQuestionErrors] = useState<Record<string, string>>({});
  const [retryAnswers, setRetryAnswers] = useState<Record<string, { optionId: string; value: string }>>({});

  useEffect(() => {
    setIndex((current) => Math.min(current, Math.max(0, pendingQuestions.length - 1)));
  }, [pendingQuestions.length]);

  const revealIndex = reveal ? pendingQuestions.findIndex((candidate) => candidate.questionId === reveal.questionId) : -1;
  useEffect(() => {
    if (revealIndex < 0) return;
    setIndex(revealIndex);
    const frame = window.requestAnimationFrame(() => cardRef.current?.focus({ preventScroll: true }));
    return () => window.cancelAnimationFrame(frame);
  }, [reveal, revealIndex]);

  const question = pendingQuestions[Math.min(index, pendingQuestions.length - 1)];
  const [displayed, setDisplayed] = useState<{ key: string; uris: Set<string> }>({ key: "", uris: new Set() });
  const displayKey = question ? `${question.questionId}:${question.questionFeedbackRevision ?? 0}` : "";
  useLayoutEffect(() => {
    setDisplayed({ key: displayKey, uris: new Set() });
  }, [displayKey]);
  const visible = Boolean(question);
  useLayoutEffect(() => {
    onVisibilityChange?.(visible);
  }, [onVisibilityChange, visible]);
  if (!question || !visible) {
    return null;
  }

  const isManualAction = inlineAction || (question.needsUserAction === true && isManualActionQuestion(question));
  const isVisualCheckpoint = question.kind === "visual_checkpoint";
  const doneLabel = t("questionCard.actionDone");
  const doneOption = isManualAction ? question.options?.find(
    (option) => option.label.trim().toLocaleLowerCase() === doneLabel.toLocaleLowerCase(),
  ) : undefined;
  const visualResolution = (option: NonNullable<AgentQuestion["options"]>[number]) => option.resolution
    || (option.id === "pass" || option.id === "fail" ? option.id : undefined);
  const availableOptions = (question.options || []).filter((option) => option !== doneOption);
  const pass = availableOptions.find(option => visualResolution(option) === "pass");
  const fail = availableOptions.find(option => visualResolution(option) === "fail");
  const pairedVisualOptions = Boolean(isVisualCheckpoint && pass && fail);
  const options = isVisualCheckpoint && pass && fail ? [pass, fail] : availableOptions;
  const actionSummary = isVisualCheckpoint ? undefined : question.userActionSummary;
  const title = t(isManualAction ? "questionCard.waitingForAction" : "questionCard.title");
  const continuationStatus = String(question.runtimeContinuation?.status || "").toLowerCase();
  const continuationDisplay = questionContinuationDisplay(question);
  const continuationActive = continuationDisplay === "active";
  const continuationSettled = continuationDisplay === "settled" && Boolean(question.runtimeContinuation);
  const customValue = customValues[question.questionId] || "";
  const adjustmentSelected = adjustingQuestionId === question.questionId && Boolean(fail);
  const runtimeToolLoopPause = question.sourceTool === "runtime_tool_loop";
  const capturePreviews = capturePreviewsForQuestion?.(question) || [];
  const resourceImageContext = resourceImageContextForQuestion?.(question);
  const visualReview = question.visualReview;
  const required = question.requiresCaptureDisplay ? question.reviewedCaptures?.map(frame => frame.resourceUri) || [] : undefined;
  const canPass = !question.unavailableCaptureIds?.length && (!required || (required.length > 0
    && displayed.key === displayKey && required.every(uri => displayed.uris.has(uri))));
  const reportDisplay = (uri: string, loaded: boolean) => setDisplayed(previous => {
    if (previous.key !== displayKey || previous.uris.has(uri) === loaded) return previous;
    const uris = new Set(previous.uris);
    if (loaded) uris.add(uri);
    else uris.delete(uri);
    return { key: displayKey, uris };
  });
  const displayedQuestion = stripVisualReviewNotice(question.question || question.questionId, visualReview?.notice);
  const optionLabel = (option: NonNullable<AgentQuestion["options"]>[number]) => isVisualCheckpoint
    ? t(`questionCard.visualCheckpoint.options.${visualResolution(option) || option.id.toLowerCase()}`, option.label)
    : option.label;
  const answer = async (optionId: string, value: string): Promise<boolean> => {
    if (submittingRef.current) return false;
    const accepting = isVisualCheckpoint && optionId === pass?.id;
    if (accepting && !canPass) return false;
    const emptyVisualRejection = Boolean(isVisualCheckpoint && fail && optionId === fail.id);
    if (!value.trim() && optionId !== "skip" && !emptyVisualRejection) {
      return false;
    }
    submittingRef.current = true;
    setBusyChoice(optionId);
    setQuestionErrors((current) => ({ ...current, [question.questionId]: "" }));
    setRetryAnswers((current) => ({ ...current, [question.questionId]: { optionId, value } }));
    const settlingKey = `${question.questionId}:${question.questionFeedbackRevision ?? 0}`;
    const submittedIndex = pendingQuestions.findIndex((candidate) => candidate.questionId === question.questionId
      && (candidate.questionFeedbackRevision ?? 0) === (question.questionFeedbackRevision ?? 0));
    setLocallySettlingQuestion(settlingKey);
    try {
      await onAnswerQuestion(question.questionId, optionId, value, accepting ? required : undefined);
      setAdjustingQuestionId("");
      setCustomValues((current) => ({ ...current, [question.questionId]: "" }));
      setRetryAnswers((current) => { const next = { ...current }; delete next[question.questionId]; return next; });
      return true;
    } catch (cause) {
      setQuestionErrors((current) => ({ ...current, [question.questionId]: cause instanceof Error ? cause.message : String(cause) }));
      setLocallySettlingQuestion((current) => current === settlingKey ? "" : current);
      if (submittedIndex >= 0) setIndex(submittedIndex);
      return false;
    } finally {
      submittingRef.current = false;
      setBusyChoice("");
    }
  };

  const content = (
    <section ref={cardRef} tabIndex={-1} data-chat-question-dock={!inlineAction || undefined}
      data-chat-user-action={isManualAction ? question.questionId : undefined}
      className={cn("rounded-xl border bg-background px-3 py-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring",
        inlineAction ? "my-1" : "mb-2", isManualAction ? "border-primary/35" : "border-border")}
      aria-label={isManualAction ? title : t("questionCard.label")}>
      <div className={cn("mb-3 flex min-w-0 items-center gap-2 px-2 text-sm", isManualAction ? "text-foreground" : "text-muted-foreground")}>
        {isManualAction ? <Hand className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" /> : <HelpCircle className="h-4 w-4 shrink-0" aria-hidden="true" />}
        <span className={cn("min-w-0 flex-1", isManualAction ? "font-semibold" : "font-normal")}>{title}</span>
        {pendingQuestions.length > 1 ? (
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              className="flex h-7 w-7 items-center justify-center rounded-md hover:bg-muted disabled:opacity-50"
              onClick={() => setIndex((current) => Math.max(0, current - 1))}
              disabled={index === 0 || Boolean(busyChoice)}
              aria-label={t("questionCard.previous")}
            >
              <ChevronLeft className="h-4 w-4" />
            </button>
            <span className="tabular-nums">{t("questionCard.position", { current: index + 1, total: pendingQuestions.length })}</span>
            <button
              type="button"
              className="flex h-7 w-7 items-center justify-center rounded-md hover:bg-muted disabled:opacity-50"
              onClick={() => setIndex((current) => Math.min(pendingQuestions.length - 1, current + 1))}
              disabled={index >= pendingQuestions.length - 1 || Boolean(busyChoice)}
              aria-label={t("questionCard.next")}
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </div>
        ) : null}
        {!inlineAction ? <button type="button" className="flex h-7 w-7 items-center justify-center rounded-md hover:bg-muted disabled:opacity-50" aria-label={t("common.close")} data-app-tooltip={t("common.close")} onClick={() => onDismissQuestion(question.questionId)} disabled={Boolean(busyChoice)}><X className="h-4 w-4" /></button> : null}
      </div>

      {!continuationActive && !continuationSettled && (visualReview || capturePreviews.length || question.unavailableCaptureIds?.length) ? (
        <ReviewImageDisplayContext.Provider value={required ? reportDisplay : null}>
        <VisualReviewEvidence key={displayKey} visualReview={visualReview} captures={capturePreviews} context={resourceImageContext}
          unavailableCaptureIds={question.unavailableCaptureIds}
          onRequestFollowup={visualReview?.followup ? message => answer("custom", message) : undefined} />
        </ReviewImageDisplayContext.Provider>
      ) : null}

      {!continuationActive && !continuationSettled && actionSummary ? (
        <div className="mb-3"><UserActionSummaryDetails summary={actionSummary} /></div>
      ) : !continuationActive && !continuationSettled && isManualAction ? (
        <div data-chat-quote-content className="mb-3 break-words px-2 text-sm"><ChatMarkdown text={displayedQuestion} /></div>
      ) : !continuationActive && !continuationSettled ? <div className="mb-2 whitespace-pre-wrap break-words px-2 text-sm font-semibold text-foreground">
        {displayedQuestion}
      </div> : null}

      {continuationActive || continuationSettled ? (
        <div className="mb-3 flex items-center gap-2 rounded-lg border border-border bg-muted/40 px-2.5 py-2 text-xs" role="status">
          <span className="min-w-0 flex-1">
            {continuationStatus === "cancelling"
              ? t("questionCard.continuationCancelling", "Stopping…")
              : continuationStatus === "blocked"
                ? t("questionCard.continuationBlocked", "Waiting for the next action")
                : continuationActive
              ? t("questionCard.continuationRunning", "Continuing this task…")
              : continuationStatus === "completed"
                ? t("questionCard.continuationCompleted", "Continuation completed")
                : continuationStatus === "cancelled"
                  ? t("questionCard.continuationCancelled", "Continuation stopped")
                  : continuationStatus === "delivered"
                    ? t("questionCard.continuationDelivered", "Continuation result delivered; inspect the transcript")
                  : question.runtimeContinuation?.error || t("questionCard.continuationFailed", "Continuation failed")}
          </span>
          {continuationActive && onStopContinuation ? (
            <button
              type="button"
              className="shrink-0 rounded-md border border-border px-2 py-1 font-medium hover:bg-muted disabled:opacity-50"
              onClick={() => void onStopContinuation(question)}
              disabled={continuationStatus === "cancelling" || (!question.runtimeContinuation?.turnId && !question.runtimeContinuation?.clientTurnId)}
            >
              {question.runtimeContinuation?.turnId || question.runtimeContinuation?.clientTurnId
                ? t("questionCard.stopContinuation", "Stop")
                : t("questionCard.continuationWaiting", "Waiting…")}
            </button>
          ) : null}
        </div>
      ) : null}

      {questionErrors[question.questionId] ? (
        <div className="mb-3 flex items-center gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-2.5 py-2 text-xs text-destructive" role="alert">
          <span className="min-w-0 flex-1 break-words">{questionErrors[question.questionId]}</span>
          <button type="button" className="shrink-0 rounded-md border border-destructive/40 px-2 py-1 font-medium hover:bg-destructive/10 disabled:opacity-50" onClick={() => { const retry = retryAnswers[question.questionId]; if (retry) void answer(retry.optionId, retry.value); }} disabled={Boolean(busyChoice)}>
            {t("questionCard.retry")}
          </button>
        </div>
      ) : null}

      {!continuationActive && !continuationSettled ? <><div className="grid gap-1.5">
        {isManualAction ? (
          <button type="button"
            className="mx-2 mb-1 inline-flex w-fit items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50"
            onClick={() => void answer(doneOption?.id || "custom", doneOption ? doneOption.value || doneOption.label : doneLabel)}
            disabled={Boolean(busyChoice)}>
            <Check className="h-4 w-4" aria-hidden="true" />
            {doneLabel}
          </button>
        ) : null}
        <div className={cn("grid gap-1.5", pairedVisualOptions && "grid-cols-2")}>
        {options.map((option, optionIndex) => {
          const value = option.value || option.label;
          const busy = busyChoice === option.id;
          return (
            <button
              key={option.id}
              type="button"
              className={cn("group min-w-0 rounded-xl border text-left transition-colors focus-visible:bg-muted disabled:opacity-50",
                pairedVisualOptions ? "flex min-h-10 items-center gap-2 border-border/70 px-3 py-2 hover:border-primary/40 hover:bg-muted"
                  : "grid grid-cols-[20px_minmax(0,1fr)_1rem] items-center gap-2 border-transparent px-2 py-2 hover:bg-muted",
                adjustmentSelected && option.id === fail?.id && "border-primary/45 bg-primary/[0.06]")}
              onClick={() => {
                if (isVisualCheckpoint && visualResolution(option) === "fail") {
                  setAdjustingQuestionId(question.questionId);
                  return;
                }
                setAdjustingQuestionId("");
                void answer(option.id, value);
              }}
              disabled={Boolean(busyChoice) || continuationActive || continuationSettled || (isVisualCheckpoint && option === pass && !canPass)}
              aria-pressed={isVisualCheckpoint && visualResolution(option) === "fail" ? adjustmentSelected : undefined}
              data-app-tooltip={option.description || option.label}
            >
              <span className="flex h-5 w-5 items-center justify-center rounded border border-border bg-muted/40 text-xs tabular-nums text-muted-foreground">
                {isVisualCheckpoint
                  ? visualResolution(option) === "pass" ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Pencil className="h-3 w-3" aria-hidden="true" />
                  : formatCount(optionIndex + 1)}
              </span>
              <span className="min-w-0">
                <span className={cn("flex min-w-0 items-center gap-2 text-sm font-normal", busy && "text-muted-foreground")}>
                  <span className="min-w-0 whitespace-pre-wrap break-words">{optionLabel(option)}</span>
                </span>
                {option.description ? <span className="block whitespace-pre-wrap break-words text-xs text-muted-foreground">{option.description}</span> : null}
              </span>
              {!isVisualCheckpoint ? <span className="text-muted-foreground opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100" aria-hidden="true">→</span> : null}
            </button>
          );
        })}
        </div>

          {isVisualCheckpoint && adjustmentSelected ? <form className="mt-2 grid gap-2 px-1" data-visual-adjustment-editor
            onSubmit={(event) => { event.preventDefault(); if (fail) void answer(fail.id, customValue.trim()); }}>
            <textarea autoFocus value={customValue}
                onChange={(event) => setCustomValues((current) => ({ ...current, [question.questionId]: event.target.value.slice(0, 2000) }))}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    event.currentTarget.form?.requestSubmit();
                  }
                }}
                maxLength={2000}
                rows={2}
                className="composite-text-input min-h-16 w-full resize-y rounded-lg bg-muted/30 px-3 py-2 text-sm leading-6 placeholder:text-muted-foreground"
                placeholder={t("questionCard.visualCheckpoint.notePlaceholder")}
                aria-label={t("questionCard.visualCheckpoint.notePlaceholder")}
                disabled={Boolean(busyChoice)} />
            <div className="flex items-center justify-end gap-2">
              <button type="button" className="rounded-md border border-border px-3 py-1.5 text-sm font-medium hover:bg-muted disabled:opacity-50"
                onClick={() => setAdjustingQuestionId("")} disabled={Boolean(busyChoice)}>{t("common.cancel")}</button>
              <button type="submit" className="rounded-md border border-primary bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
                disabled={Boolean(busyChoice)}>{t("chat.send")}</button>
            </div>
          </form> : isVisualCheckpoint && onReplyInChat ? <div className="mt-2 flex justify-end px-1">
            <button type="button" className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-sm hover:bg-muted disabled:opacity-50"
              onClick={() => onReplyInChat(question.questionId)} disabled={Boolean(busyChoice)}
              data-question-reply-in-chat={question.questionId}>
              <Pencil className="h-3.5 w-3.5" aria-hidden="true" />{t("questionCard.replyInChat")}
            </button>
          </div> : null}

          {!runtimeToolLoopPause && !isVisualCheckpoint ? <form
            className="mt-2 flex min-w-0 items-center gap-2 px-1 py-1"
            onSubmit={(event) => {
              event.preventDefault();
              void answer("custom", customValue.trim());
            }}
          >
            {onReplyInChat ? (
              <button type="button"
                className="shrink-0 rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50"
                onClick={() => onReplyInChat(question.questionId)}
                disabled={Boolean(busyChoice)}
                data-question-reply-in-chat={question.questionId}
                aria-label={t("questionCard.replyInChat")} data-app-tooltip={t("questionCard.replyInChat")}>
                <Pencil className="h-4 w-4" aria-hidden="true" />
              </button>
            ) : <Pencil className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />}
            <input
              type="text"
              value={customValue}
              onChange={(event) => setCustomValues((current) => ({ ...current, [question.questionId]: event.target.value.slice(0, 2000) }))}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  if (!event.shiftKey) event.currentTarget.form?.requestSubmit();
                }
              }}
              maxLength={2000}
              className="composite-text-input h-6 min-w-0 flex-1 bg-transparent text-base leading-6 placeholder:text-muted-foreground"
              placeholder={t("questionCard.customPlaceholder")}
              aria-label={t("questionCard.customPlaceholder")}
              disabled={Boolean(busyChoice) || continuationActive || continuationSettled}
            />
            <div className="flex shrink-0 items-center justify-end gap-2">
              <button
                type="button"
                className="rounded-full border border-border px-2.5 py-1 text-sm hover:bg-muted disabled:opacity-50"
                onClick={() => void answer("skip", t("questionCard.skipAnswer"))}
                disabled={Boolean(busyChoice) || continuationActive || continuationSettled}
              >
                {t("questionCard.skip")}
              </button>
              <button
                type="submit"
                className="rounded-full bg-primary px-3 py-1 text-sm font-medium text-primary-foreground disabled:bg-muted-foreground/50"
                disabled={!customValue.trim() || Boolean(busyChoice) || continuationActive || continuationSettled}
              >
                {t("chat.send")}
              </button>
            </div>
          </form> : null}
      </div>

      </> : null}
    </section>
  );
  return resourceImageContext ? (
    <ChatResourceImageContext.Provider value={resourceImageContext}>{content}</ChatResourceImageContext.Provider>
  ) : content;
}
