import { useId, useLayoutEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "./button";
import { Input } from "./input";
import { ModalShell } from "./modal-shell";

export type DialogAction = {
  title: string;
  description?: string;
  confirmLabel: string;
  destructive?: boolean;
  initialValue?: string;
  onConfirm?: (value: string) => void;
};

export function ActionDialog({ action, onClose }: { action: DialogAction; onClose: () => void }) {
  const { t } = useTranslation();
  const titleId = useId();
  const descriptionId = useId();
  const input = useRef<HTMLInputElement>(null);
  useLayoutEffect(() => {
    if (input.current) {
      input.current.focus();
      input.current.select();
    }
  }, []);
  const close = onClose;

  return (
    <ModalShell open onClose={close} labelledBy={titleId} describedBy={action.description ? descriptionId : undefined}
      initialFocusRef={input} className="w-[min(26rem,90vw)] p-5">
      <form onSubmit={event => {
        event.preventDefault();
        const value = input.current?.value ?? "";
        close();
        action.onConfirm?.(value);
      }}>
        <h2 id={titleId} className="text-base font-semibold">{action.title}</h2>
        {action.description && <p id={descriptionId} className="mt-2 break-words text-sm text-muted-foreground">{action.description}</p>}
        {action.initialValue !== undefined && <Input spellCheck={false} autoCorrect="off" autoCapitalize="off" ref={input} aria-labelledby={titleId} defaultValue={action.initialValue}
          className="mt-4 w-full" />}
        <div className="mt-5 flex justify-end gap-2">
          {action.onConfirm && <Button type="button" variant="outline" onClick={close}>{t("common.cancel")}</Button>}
          <Button type="submit" variant={action.destructive ? "danger" : "primary"}>{action.confirmLabel}</Button>
        </div>
      </form>
    </ModalShell>
  );
}
