import { createElement, type ComponentPropsWithoutRef } from "react";
import { cn } from "../../lib/utils";

type CardElement = "div" | "section" | "article" | "details" | "form";

export function Card<T extends CardElement = "div">({
  as,
  className,
  ...props
}: { as?: T } & ComponentPropsWithoutRef<T>) {
  return createElement(as ?? "div", {
    ...props,
    className: cn("rounded-xl border border-border bg-card text-card-foreground shadow-panel", className),
  });
}
