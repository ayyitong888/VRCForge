import { useEffect, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { ArrowUp, ListEnd, Paperclip, Pencil, Play, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { AgentApproval, AgentQuestion } from "../../lib/api";
import type { ApprovalActionState, ChatAttachment } from "../../lib/chat-types";
import { useChatInputPrediction, type PredictionOptions } from "../../hooks/use-chat-input-prediction";
import { useComposerDraftSubscription, type ComposerDraftStore } from "../../hooks/use-composer-draft";
import { Composer } from "./composer";
import { ScopedPendingApprovalCard } from "../approvals/scoped-pending-approval-card";
import { Button } from "../ui/button";

export type QueuedChatTurn = {
  id: string;
  text: string;
  attachments: ChatAttachment[];
  queueStatus?: "steering" | "queued" | "waiting_for_resources" | "delivery_unverified" | "paused" | "cancelled";
  queueActionError?: { action: "enqueue" | "steer" | "edit" | "remove"; failure: "timed_out" | "failed" };
  staleBranch?: boolean;
  queueTransition?: "enqueue" | "dispatch";
  composerQueued?: boolean;
};

const QUEUE_VISIBLE_ROWS = 5;

export type ComposerPrediction = { options: Omit<PredictionOptions, "hasDraft"> };

export function ChatReplyModeBanner({ question, onCancel }: { question?: AgentQuestion; onCancel?: () => void }) {
  const { t } = useTranslation();
  if (!question) return null;
  return <div className="mb-2 flex items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 px-2.5 py-2 text-xs" data-question-reply-mode>
    <span className="min-w-0 flex-1 truncate">{t("questionCard.replyInChat")}: {question.header || question.question || question.questionId}</span>
    <button type="button" className="shrink-0 rounded border border-border px-2 py-1 hover:bg-muted" onClick={onCancel}>{t("common.cancel")}</button>
  </div>;
}

function PendingQueuedTurnCard({
  turn,
  sending,
  onEdit,
  onRemove,
  onSteer,
  onResume,
}: {
  turn: QueuedChatTurn;
  sending: boolean;
  onEdit?: (turnId: string) => void | Promise<unknown>;
  onRemove?: (turnId: string) => void | Promise<unknown>;
  onSteer?: (turnId: string) => void | Promise<unknown>;
  onResume?: () => void;
}) {
  const { t } = useTranslation();
  const [activeAction, setActiveAction] = useState<"steer" | "edit" | "remove" | null>(null);
  const busy = activeAction !== null || Boolean(turn.queueTransition);
  const actionErrorText = turn.queueActionError?.failure === "timed_out"
    ? t("chat.queueActionTimedOut") : t("chat.queueActionFailed");
  const runAction = async (action: "steer" | "edit" | "remove", callback?: (turnId: string) => void | Promise<unknown>) => {
    if (busy) return;
    setActiveAction(action);
    try {
      await callback?.(turn.id);
    } finally {
      setActiveAction(null);
    }
  };
  const firstAttachment = turn.attachments[0];
  const imagePreview = firstAttachment?.type.startsWith("image/") ? firstAttachment.dataUrl : undefined;
  return (
    <div className="group flex h-9 items-center gap-2 px-3" data-chat-pending-turn={turn.id}>
      <ListEnd className="h-3.5 w-3.5 shrink-0 text-muted-foreground/60" aria-hidden="true" />
      {firstAttachment ? (
        <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground" data-app-tooltip={turn.attachments.map((attachment) => attachment.name).join(", ")} data-chat-pending-turn-attachments>
          {imagePreview ? <img src={imagePreview} alt={firstAttachment.name} className="h-6 w-6 rounded object-contain" /> : <Paperclip className="h-4 w-4" aria-hidden="true" />}
          {turn.attachments.length > 1 ? <span>{turn.attachments.length}</span> : null}
        </span>
      ) : null}
      <p className="min-w-0 flex-1 truncate text-sm" data-chat-pending-turn-preview>{turn.text || t("chat.pendingQueue")}</p>
      <div className="flex shrink-0 items-center gap-0.5 text-muted-foreground/70 group-hover:text-muted-foreground group-focus-within:text-muted-foreground">
        {turn.queueActionError ? <span id={`chat-pending-action-status-${turn.id}`} role="status" aria-live="polite" data-chat-pending-action-status data-app-tooltip={actionErrorText} className="max-w-48 truncate text-[10px] text-destructive">{actionErrorText}</span> : null}
        {sending && !turn.staleBranch ? (
          <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={turn.queueActionError?.action === "steer" ? actionErrorText : t("chat.sendQueuedNow")} aria-label={t("chat.sendQueuedNow")} aria-describedby={turn.queueActionError?.action === "steer" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy} onClick={() => void runAction("steer", onSteer)} data-chat-pending-turn-steer={turn.id}>
            <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        ) : null}
        {!sending && !turn.staleBranch && !turn.queueTransition && onResume ? <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.resumeFollowups")} aria-label={t("chat.resumeFollowups")} onClick={onResume} data-chat-resume-followups><Play className="h-3.5 w-3.5" aria-hidden="true" /></Button> : null}
        <Button type="button" variant="ghost" size="icon-sm" className="p-0"
          aria-label={t("chat.editQueued")} data-app-tooltip={turn.queueActionError?.action === "edit" ? actionErrorText : t("chat.editQueued")} aria-describedby={turn.queueActionError?.action === "edit" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy}
          onClick={async () => {
            await runAction("edit", onEdit);
          }}
          data-chat-pending-turn-edit={turn.id}
        >
          <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" aria-label={t("chat.removeQueued")} data-app-tooltip={turn.queueActionError?.action === "remove" ? actionErrorText : t("chat.removeQueued")} aria-describedby={turn.queueActionError?.action === "remove" ? `chat-pending-action-status-${turn.id}` : undefined} disabled={busy} onClick={() => void runAction("remove", onRemove)} data-chat-pending-turn-remove={turn.id}>
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}

function PredictiveComposer({ prediction, ...props }: ComponentProps<typeof Composer> & { prediction: ComposerPrediction }) {
  const controller = useChatInputPrediction({ ...prediction.options, hasDraft: Boolean(props.input),
    eligible: prediction.options.eligible && !props.attachments?.length });
  return <Composer {...props} inputSuggestion={controller.suggestion} onInputActivity={controller.onInputActivity}
    onDismissInputSuggestion={controller.dismiss}
    setInput={(value) => { controller.onInputActivity(); props.setInput(value); }} />;
}

export function ChatInputDock({
  draftStore, draftScope, prediction, questionDock, queued,
  pendingReplyQuestion, approvalBlocks, approvalActions, hasLiveApproval = false, approvalReveal, approvalDisabled,
  onApprove, onReject, onModifyApproval, onEditQueuedTurn, onRemoveQueuedTurn,
  onSteerQueuedTurn, onResumeQueue, onCancelQueue, ...props
}: ComponentProps<typeof Composer> & {
  draftStore?: ComposerDraftStore;
  draftScope: string;
  prediction?: ComposerPrediction;
  questionDock: ReactNode;
  queued: readonly QueuedChatTurn[];
  pendingReplyQuestion?: AgentQuestion;
  approvalBlocks: AgentApproval[];
  approvalActions: Record<string, ApprovalActionState>;
  hasLiveApproval?: boolean;
  approvalReveal?: { approvalId: string } | null;
  approvalDisabled: boolean;
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  onModifyApproval: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
  onEditQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  onRemoveQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  onSteerQueuedTurn?: (turnId: string) => void | Promise<unknown>;
  onResumeQueue?: () => void;
  onCancelQueue?: () => void;
}) {
  const { t } = useTranslation();
  const pendingQueueScrollRef = useRef<HTMLDivElement>(null);
  const previousQueueSizeRef = useRef(0);
  useEffect(() => {
    const list = pendingQueueScrollRef.current;
    if (list && queued.length > QUEUE_VISIBLE_ROWS && queued.length > previousQueueSizeRef.current) list.scrollTop = list.scrollHeight;
    previousQueueSizeRef.current = queued.length;
  }, [queued.length]);
  const draft = useComposerDraftSubscription(draftStore, draftScope, { input: props.input, attachments: props.attachments ?? [] });
  const composer = { ...props, input: draft.input, attachments: draft.attachments,
    onRemoveUnityCapture: draftStore && !draft.unityCaptureRequested ? undefined : props.onRemoveUnityCapture,
    submissionBlocked: !pendingReplyQuestion && approvalBlocks.some(approval => approval.status === "pending") };
  const pendingQueue = queued.length ? (
    <section className="mx-4 -mb-2 rounded-t-xl border border-b-0 border-border/70 bg-card pb-2" aria-label={t("chat.pendingQueue")} data-chat-pending-queue>
      <div
        ref={pendingQueueScrollRef}
        className="overflow-y-auto overscroll-contain focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
        style={{ maxHeight: `${QUEUE_VISIBLE_ROWS * 2.25}rem` }}
        tabIndex={queued.length > QUEUE_VISIBLE_ROWS ? 0 : undefined}
        data-chat-pending-queue-scroll
      >
        {queued.map((turn) => (
          <PendingQueuedTurnCard
            key={turn.id}
            turn={turn}
            sending={props.sending}
            onEdit={onEditQueuedTurn}
            onRemove={onRemoveQueuedTurn}
            onSteer={onSteerQueuedTurn}
            onResume={queued.length === 1 ? onResumeQueue : undefined}
          />
        ))}
      </div>
      {queued.length > 1 && !props.sending && queued.every((turn) => !turn.queueTransition) ? (
        <div className="flex justify-end gap-1 px-2 pb-1 text-muted-foreground" data-chat-followup-controls>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.resumeFollowups")} aria-label={t("chat.resumeFollowups")} onClick={onResumeQueue} data-chat-resume-followups>
            <Play className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        <Button type="button" variant="ghost" size="icon-sm" className="p-0" data-app-tooltip={t("chat.cancelFollowups")} aria-label={t("chat.cancelFollowups")} onClick={onCancelQueue} data-chat-cancel-followups>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      ) : null}
    </section>
  ) : null;
  const approvalCard = !pendingReplyQuestion && approvalBlocks.length ? <ScopedPendingApprovalCard approvals={approvalBlocks}
    actions={approvalActions} disabled={approvalDisabled} expandByDefault={hasLiveApproval}
    reveal={hasLiveApproval ? approvalReveal : null} onApprove={onApprove} onReject={onReject}
    onModifyApproval={onModifyApproval} /> : null;
  return <>{questionDock}{pendingQueue}{approvalCard}{prediction
    ? <PredictiveComposer {...composer} prediction={prediction} />
    : <Composer {...composer} />}</>;
}
