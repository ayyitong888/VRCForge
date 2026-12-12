import { Input } from "../ui/input";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../ui/button";
import type { SessionHandoffSummary } from "../../lib/api/session-handoff";
import { VrcforgeDeepLink } from "./chat-deep-link";
import { chatDeepLink } from "../../lib/chat-deep-link";

export function SessionHandoffCard({ handoff, onAccept, onDismiss, onPause, onResume, onReply, busy, readOnly, initialSource, onOpenSource }: {
  handoff: SessionHandoffSummary & { summary?: string };
  onAccept: () => void; onDismiss: () => void; onPause?: () => void; onResume?: () => void; onReply?: (text: string) => void;
  busy?: boolean; readOnly?: boolean; initialSource?: "agent" | "user" | "harness"; onOpenSource?: (chatId: string) => void;
}) {
  const { t } = useTranslation();
  const [reply, setReply] = useState("");
  const fullSummary = handoff.summary || t("sessionHandoff.defaultSummary");
  const summary = initialSource ? fullSummary : fullSummary.slice(0, 500);
  const kind = t(`sessionHandoff.kind.${handoff.kind}`, { defaultValue: handoff.kind });
  const status = handoff.status === "paused" ? t("sessionHandoff.pause") : t(`sessionHandoff.status.${handoff.status}`, { defaultValue: handoff.status });
  return (
    <section data-vrcforge-session-handoff={handoff.id} className="rounded-xl border border-border bg-muted/40 p-3">
      <div className="flex flex-wrap items-center justify-between gap-1 text-xs text-muted-foreground">
        <span>{initialSource === "agent" ? t("sessionHandoff.initialAgent")
          : initialSource === "user" ? t("sessionHandoff.initialHuman")
          : t("sessionHandoff.kindStatus", { kind, status })}</span>
        {initialSource && handoff.source_chat_id ? (
          <VrcforgeDeepLink href={chatDeepLink(handoff.source_chat_id)}
            onOpenFallback={onOpenSource ? () => onOpenSource(handoff.source_chat_id) : undefined}>
            {t("chat.handoffSource")}
          </VrcforgeDeepLink>
        ) : null}
      </div>
      <p className={initialSource ? "mt-1 whitespace-pre-wrap break-words text-sm" : "mt-1 text-sm"}>{summary}</p>
      <div className="mt-1 text-2xs text-muted-foreground">{t("sessionHandoff.revisionPair", { source: handoff.source_revision, target: handoff.target_revision })}</div>
      {!readOnly && <>
      {handoff.status === "pending_review" || handoff.status === "claimed" ? (
        <div className="mt-2 flex gap-2"><Button size="xs" disabled={busy} onClick={onAccept}>{t("sessionHandoff.accept")}</Button><Button size="xs" variant="outline" disabled={busy} onClick={onDismiss}>{t("sessionHandoff.dismiss")}</Button>{onPause ? <Button size="xs" variant="outline" disabled={busy} onClick={onPause}>{t("sessionHandoff.pause")}</Button> : null}</div>
      ) : null}
      {handoff.status === "paused" && onResume ? <div className="mt-2 flex gap-2"><Button size="xs" disabled={busy} onClick={onResume}>{t("sessionHandoff.resume")}</Button></div> : null}
      {handoff.kind === "question" && onReply ? <div className="mt-2 flex items-center gap-2"><Input spellCheck size="sm" className="flex-1" value={reply} maxLength={2000} disabled={busy} onChange={(event) => setReply(event.target.value)} placeholder={t("sessionHandoff.replyPlaceholder")} /><Button size="xs" disabled={busy || !reply.trim()} onClick={() => { onReply(reply.trim()); setReply(""); }}>{t("sessionHandoff.reply")}</Button></div> : null}
      </>}
    </section>
  );
}
