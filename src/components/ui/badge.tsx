import * as React from "react";
import { cn } from "../../lib/utils";

export type BadgeTone = "default" | "ok" | "warn" | "danger" | "info" | "muted";

const toneClasses: Record<BadgeTone, string> = {
  default: "border-primary/30 bg-primary/10 text-primary",
  ok: "border-success/30 bg-success/10 text-success",
  warn: "border-warning/30 bg-warning/10 text-warning",
  info: "border-info/30 bg-info/10 text-info",
  danger: "border-destructive/30 bg-destructive/10 text-destructive",
  muted: "border-border bg-muted text-muted-foreground",
};

export function Badge({
  className,
  tone = "default",
  ...props
}: React.HTMLAttributes<HTMLSpanElement> & { tone?: BadgeTone }) {
  return (
    <span
      className={cn("inline-flex h-7 items-center rounded-md border px-2.5 text-xs font-medium", toneClasses[tone], className)}
      {...props}
    />
  );
}
