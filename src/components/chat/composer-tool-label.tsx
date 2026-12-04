import { Camera, ClipboardList, MousePointer2, Network, X } from "lucide-react";
import type { ButtonHTMLAttributes } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "../../lib/utils";

export function ComposerToolLabel({ tool, className, onClick, ...buttonProps }: ButtonHTMLAttributes<HTMLButtonElement> & {
  tool: "desktop" | "plan" | "screenshot" | "orchestrator";
}) {
  const { t } = useTranslation();
  const label = t(tool === "desktop" ? "settings.computerUse" : `composerAction.${tool}`);
  const Icon = tool === "desktop" ? MousePointer2 : tool === "plan" ? ClipboardList : tool === "orchestrator" ? Network : Camera;
  const style = cn("inline-flex max-w-full items-center gap-1.5 rounded-md px-1.5 py-0.5 text-sm font-medium text-primary", className);
  const content = (
    <>
      <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>{label}</span>
    </>
  );

  return onClick ? (
    <button
      type="button"
      className={cn(style, "hover:bg-primary/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring")}
      aria-label={`${t("attachments.remove")} ${label}`}
      onClick={onClick}
      {...buttonProps}
    >
      {content}
      <X className="h-3.5 w-3.5 shrink-0 opacity-65" aria-hidden="true" />
    </button>
  ) : (
    <span className={style} data-message-tool={tool}>{content}</span>
  );
}
