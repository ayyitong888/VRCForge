import { AlertCircle, AlertTriangle, Info } from "lucide-react";
import type { HTMLAttributes, ReactNode } from "react";
import { cn } from "../../lib/utils";

const toneStyles = {
  error: { Icon: AlertCircle, color: "border-destructive/30 bg-destructive/10 text-destructive" },
  warning: { Icon: AlertTriangle, color: "border-amber-500/30 bg-amber-500/10 text-amber-900 dark:text-amber-200" },
  info: { Icon: Info, color: "border-sky-500/30 bg-sky-500/10 text-sky-900 dark:text-sky-200" },
};

type InlineAlertProps = HTMLAttributes<HTMLDivElement> & {
  tone: keyof typeof toneStyles;
  action?: ReactNode;
};

export function InlineAlert({ tone, action, className, children, ...props }: InlineAlertProps) {
  const { Icon, color } = toneStyles[tone];
  return (
    <div role={tone === "error" ? "alert" : "status"} {...props} className={cn("flex min-w-0 items-center gap-2 rounded-md border px-3 py-2 text-xs", color, className)}>
      <Icon aria-hidden="true" className="h-4 w-4 shrink-0" />
      <div className="min-w-0 flex-1 break-words">{children}</div>
      {action && <div className="flex flex-wrap items-center justify-end gap-1">{action}</div>}
    </div>
  );
}
