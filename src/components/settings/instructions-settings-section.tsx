import { Textarea } from "../ui/textarea";
import { Loader2 } from "lucide-react";
import type { FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";

type Props = {
  agentNotes: string;
  agentNotesLoaded: boolean;
  agentNotesPath: string;
  notesMessage: string;
  savingNotes: boolean;
  onAgentNotesChange: (value: string) => void;
  onSaveNotes: (event: FormEvent) => void;
};

export function InstructionsSettingsSection({
  agentNotes,
  agentNotesLoaded,
  agentNotesPath,
  notesMessage,
  savingNotes,
  onAgentNotesChange,
  onSaveNotes,
}: Props) {
  const { t } = useTranslation();
  return (
    <section className="pb-6" data-settings-panel="instructions">
      <div className="flex min-w-0 items-center gap-2">
        <h2 className="truncate text-base font-semibold">{t("settings.customInstructions")}</h2>
        {notesMessage ? (
          <Badge tone="ok" className="shrink-0">
            {notesMessage}
          </Badge>
        ) : null}
      </div>
      <p className="mt-1 text-sm text-muted-foreground">{t("settings.customInstructionsDesc")}</p>
      {agentNotesPath ? <p className="mt-1 truncate text-xs text-muted-foreground/70">{agentNotesPath}</p> : null}
      <form onSubmit={onSaveNotes} className="mt-4">
        <Textarea spellCheck
          value={agentNotes}
          onChange={(event) => onAgentNotesChange(event.target.value)}
          disabled={!agentNotesLoaded}
          placeholder={agentNotesLoaded ? t("settings.customInstructionsPlaceholder") : t("settings.customInstructionsDisabled")}
          className="min-h-56 w-full resize-y rounded-xl px-4 py-3 leading-relaxed disabled:bg-muted"
        />
        <div className="mt-3 flex justify-end">
          <Button type="submit" disabled={savingNotes || !agentNotesLoaded}>
            {savingNotes ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            {t("common.save")}
          </Button>
        </div>
      </form>
    </section>
  );
}
