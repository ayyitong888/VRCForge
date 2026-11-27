import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ProjectDeleteDialogMode } from "../../hooks/use-project-management";
import { Button } from "../ui/button";
import { Input } from "../ui/input";
import { ModalShell } from "../ui/modal-shell";

export function DeleteProjectDialog({
  path,
  mode,
  onCancel,
  onConfirm,
}: {
  path: string;
  mode: ProjectDeleteDialogMode;
  onCancel: () => void;
  onConfirm: (confirmation: string) => Promise<void>;
}) {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement>(null);
  const submittingRef = useRef(false);
  const [confirmation, setConfirmation] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const confirmationMatches = confirmation === "DeLeTe";

  useEffect(() => {
    if (!submitting) inputRef.current?.focus();
  }, [submitting]);

  async function submit() {
    if (submittingRef.current || !confirmationMatches) return;
    submittingRef.current = true;
    setSubmitting(true);
    setError("");
    try {
      await onConfirm(confirmation);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setConfirmation("");
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  }

  return (
    <ModalShell
      open
      labelledBy="delete-project-title"
      describedBy="delete-project-description delete-project-path"
      initialFocusRef={inputRef}
      canDismiss={() => !submittingRef.current}
      onClose={onCancel}
      className="w-[min(28rem,90vw)]"
    >
      <form onSubmit={(event) => event.preventDefault()}>
        <h2 id="delete-project-title" className="text-base font-semibold text-destructive">{t("project.deleteProject")}</h2>
        <p id="delete-project-description" className="mt-3 text-sm text-muted-foreground">
          {t(mode === "unregister" ? "project.unregisterProjectDescription" : "project.deleteProjectDescription")}
        </p>
        <p id="delete-project-path" className="mt-3 select-text break-all rounded-md bg-muted px-3 py-2 font-mono text-xs">{path}</p>
        <label htmlFor="delete-project-confirmation" className="mt-4 block text-sm">{t("project.deleteProjectPrompt")}</label>
        <Input
          autoCorrect="off"
          autoCapitalize="off"
          ref={inputRef}
          id="delete-project-confirmation"
          autoComplete="off"
          spellCheck={false}
          disabled={submitting}
          value={confirmation}
          onChange={(event) => setConfirmation(event.target.value)}
          className="mt-2 w-full py-2 focus-visible:ring-2 focus-visible:ring-primary disabled:opacity-50"
        />
        {error ? <p role="alert" className="mt-3 break-words text-sm text-destructive">{error}</p> : null}
        <div className="mt-5 flex justify-end gap-2">
          <Button type="button" variant="outline" disabled={submitting} onClick={onCancel}>{t("deleteModal.cancel")}</Button>
          <Button type="submit" variant="danger" className="project-delete-confirm" aria-busy={submitting || undefined}
            disabled={submitting || !confirmationMatches}
            onClick={(event) => {
              if (event.nativeEvent.isTrusted) void submit();
            }}>
            {t(submitting ? "project.deletingProject" : "project.deleteProject")}
          </Button>
        </div>
      </form>
    </ModalShell>
  );
}
