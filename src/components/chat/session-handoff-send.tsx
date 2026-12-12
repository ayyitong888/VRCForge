import { Textarea } from "../ui/textarea";
import { useMemo, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { sendSessionHandoff } from "../../lib/api/session-handoff";
import { Button } from "../ui/button";
import { AppSelect } from "../ui/app-select";

export type SessionHandoffTargetChat = {
  id: string;
  title: string;
};

const NEW_CONVERSATION = "__new_handoff_conversation__";

export function SessionHandoffSend({
  endpoint,
  sourceChatId,
  targetChats,
  targetProjects = [],
  open,
  onOpenChange,
  beforeSend,
  onCreated,
}: {
  endpoint: string;
  sourceChatId: string;
  targetChats: SessionHandoffTargetChat[];
  targetProjects?: Array<{ path: string; title: string }>;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  beforeSend?: (sourceChatId: string) => Promise<void>;
  onCreated?: (chatId: string, sourceChatId: string) => void;
}) {
  const { t } = useTranslation();
  const [targetChatId, setTargetChatId] = useState("");
  const [projectSelection, setProjectSelection] = useState("inherit");
  const [goal, setGoal] = useState("");
  const [status, setStatus] = useState<"idle" | "sending" | "sent" | "failed">("idle");
  const availableTargets = useMemo(() => {
    const seen = new Set<string>();
    return targetChats.filter((target) => {
      const id = target.id.trim();
      if (!id || id === sourceChatId || seen.has(id)) return false;
      seen.add(id);
      return true;
    });
  }, [sourceChatId, targetChats]);
  const createNew = targetChatId === NEW_CONVERSATION;
  const selectedTargetId = createNew || availableTargets.some((target) => target.id === targetChatId) ? targetChatId : "";

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const boundedGoal = goal.trim().slice(0, 2000);
    if (!sourceChatId || !selectedTargetId || !boundedGoal || status === "sending") return;
    setStatus("sending");
    try {
      await beforeSend?.(sourceChatId);
      const projectPath = projectSelection === "general" ? "" : targetProjects.find(
        (project) => `project:${project.path}` === projectSelection,
      )?.path;
      const receipt = await sendSessionHandoff(endpoint, {
        sourceChatId,
        ...(createNew ? {} : { targetChatId: selectedTargetId }),
        ...(createNew && projectPath !== undefined ? { projectPath } : {}),
        payload: {
          goal: boundedGoal,
          completed: false,
          decisions: [],
          blockers: [],
          nextAction: "",
          question: "",
        },
      });
      if (!receipt.ok || (createNew && !receipt.chatId)) {
        setStatus("failed");
        return;
      }
      setGoal("");
      setStatus("sent");
      if (createNew && receipt.chatId) onCreated?.(receipt.chatId, sourceChatId);
    } catch {
      setStatus("failed");
    }
  };

  if (!sourceChatId) return null;
  return (
    <details className="rounded-xl border border-border/70 bg-muted/30 px-3 py-2" data-session-handoff-send open={open} onToggle={(event) => onOpenChange?.(event.currentTarget.open)}>
      <summary className="cursor-pointer text-xs font-medium">
        {t("sessionHandoffSend.title", { defaultValue: "Send handoff" })}
      </summary>
      <form className="mt-3 grid gap-2" onSubmit={submit}>
        <label className="grid gap-1 text-xs text-muted-foreground">
          {t("sessionHandoffSend.targetChat", { defaultValue: "Target chat" })}
          <AppSelect
            className="rounded px-2 py-1.5"
            value={selectedTargetId}
            required
            disabled={status === "sending"}
            onValueChange={(value) => { setTargetChatId(value); setStatus("idle"); }}
            options={[
              { value: "", label: t("sessionHandoffSend.chooseTarget", { defaultValue: "Choose a chat" }) },
              { value: NEW_CONVERSATION, label: t("sessionHandoffSend.newConversation", { defaultValue: "New conversation" }) },
              ...availableTargets.map((target) => ({ value: target.id, label: target.title.slice(0, 120) || target.id.slice(0, 32) })),
            ]}
          />
        </label>
        {createNew ? (
          <label className="grid gap-1 text-xs text-muted-foreground">
            {t("sessionHandoffSend.projectScope")}
            <AppSelect className="rounded px-2 py-1.5" value={projectSelection} disabled={status === "sending"}
              onValueChange={setProjectSelection} options={[
                { value: "inherit", label: t("sessionHandoffSend.inheritProject") },
                { value: "general", label: t("sessionHandoffSend.generalProject") },
                ...targetProjects.map((project) => ({ value: `project:${project.path}`, label: project.title || project.path })),
              ]} />
          </label>
        ) : null}
        <Textarea spellCheck
          className="min-h-16 resize-y px-2 py-1.5 text-xs"
          value={goal}
          maxLength={2000}
          required
          disabled={status === "sending"}
          placeholder={t("sessionHandoffSend.goalPlaceholder", { defaultValue: "What should the target chat continue?" })}
          onChange={(event) => { setGoal(event.target.value); setStatus("idle"); }}
        />
        <div className="flex items-center justify-between gap-2">
          <span className="text-2xs text-muted-foreground" aria-live="polite">
            {status === "sent"
              ? t("sessionHandoffSend.sent", { defaultValue: "Handoff sent." })
              : status === "failed"
                ? t("sessionHandoffSend.unavailable", { defaultValue: "Handoff could not be sent." })
                : ""}
          </span>
          <Button type="submit" size="xs" disabled={!selectedTargetId || !goal.trim() || status === "sending"}>
            {status === "sending"
              ? t("sessionHandoffSend.sending", { defaultValue: "Sending…" })
              : createNew
                ? t("sessionHandoffSend.createAndSend", { defaultValue: "Create with handoff" })
                : t("sessionHandoffSend.send", { defaultValue: "Send" })}
          </Button>
        </div>
      </form>
    </details>
  );
}
