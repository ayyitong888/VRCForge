import { Inbox, type LucideIcon } from "lucide-react";
import type { HTMLAttributes, ReactNode } from "react";
import { cn } from "../../lib/utils";

type EmptyStateProps = HTMLAttributes<HTMLDivElement> & {
  icon?: LucideIcon;
  action?: ReactNode;
};

export function EmptyState({ icon: Icon = Inbox, action, className, children, ...props }: EmptyStateProps) {
  return (
    <div {...props} className={cn("flex min-w-0 items-center gap-3 rounded-lg border border-border/70 bg-muted/25 px-4 py-3 text-sm text-muted-foreground", className)}>
      <Icon aria-hidden="true" className="h-5 w-5 shrink-0" />
      <div className="min-w-0 flex-1 break-words">{children}</div>
      {action && <div className="shrink-0">{action}</div>}
    </div>
  );
}
