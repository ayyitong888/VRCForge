import { useEffect, useRef, useState } from "react";
import { ArrowUp, ListEnd, Paperclip, Pencil, Play, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ChatAttachment } from "../../lib/chat-types";
import { Button } from "../ui/button";

export type QueuedChatTurn = {
  id: string;
  text: string;
  attachments: ChatAttachment[];
  queueStatus?: "steering" | "queued" | "waiting_for_resources" | "delivery_unverified" | "paused" | "cancelled";
  deferredSteer?: boolean;
  queueActionError?: { action: "enqueue" | "steer" | "edit" | "remove"; failure: "timed_out" | "failed" };
  staleBranch?: boolean;
  queueTransition?: "enqueue" | "dispatch";
  composerQueued?: boolean;
};

const QUEUE_VISIBLE_ROWS = 5;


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
  const status = turn.queueTransition || turn.queueActionError?.action === "edit" || turn.queueActionError?.action === "remove" ? undefined
    : turn.queueStatus === "delivery_unverified" ? t("chat.deliveryUnverifiedShort")
    : turn.queueStatus === "paused" ? t("chat.paused")
    : turn.queueStatus === "waiting_for_resources" ? t("chat.waitingForResources")
    : turn.queueStatus === "queued" && turn.deferredSteer && sending ? t("chat.queued")
    : undefined;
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
        {status || turn.queueActionError ? (
          <span id={`chat-pending-action-status-${turn.id}`} role="status" aria-live="polite" data-chat-pending-action-status
            data-app-tooltip={turn.queueActionError ? actionErrorText : status}
            className={`max-w-48 truncate text-[10px] ${turn.queueActionError ? "text-destructive" : ""}`}>
            {status || actionErrorText}
          </span>
        ) : null}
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

export function PendingQueue({
  queued, sending, drafts, onEditQueuedTurn, onRemoveQueuedTurn, onSteerQueuedTurn, onResumeQueue, onCancelQueue,
}: {
  queued: readonly QueuedChatTurn[];
  sending: boolean;
  drafts?: boolean;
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
  return queued.length ? (
    <section className="mx-4 -mb-2 rounded-t-xl border border-b-0 border-border/70 bg-card pb-2" aria-label={t(drafts ? "chat.unsentDrafts" : "chat.pendingQueue")} data-chat-pending-queue>
      {drafts && <p className="px-3 pt-2 text-xs text-muted-foreground" data-chat-unsent-drafts>{t("chat.unsentDrafts")}</p>}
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
            sending={sending}
            onEdit={onEditQueuedTurn}
            onRemove={onRemoveQueuedTurn}
            onSteer={onSteerQueuedTurn}
            onResume={queued.length === 1 ? onResumeQueue : undefined}
          />
        ))}
      </div>
      {!drafts && queued.length > 1 && !sending && queued.every((turn) => !turn.queueTransition) ? (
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
}
