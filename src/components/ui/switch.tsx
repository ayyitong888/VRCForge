import { forwardRef, type InputHTMLAttributes } from "react";
import { cn } from "../../lib/utils";

export type SwitchProps = Omit<InputHTMLAttributes<HTMLInputElement>, "type">;

/** A native checkbox with switch presentation and native form/keyboard behavior. */
export const Switch = forwardRef<HTMLInputElement, SwitchProps>(function Switch({ className, ...props }, ref) {
  return (
    <input
      {...props}
      ref={ref}
      type="checkbox"
      role="switch"
      className={cn(
        "relative h-7 w-12 shrink-0 cursor-pointer appearance-none rounded-full border border-border bg-muted align-middle transition-colors checked:border-primary checked:bg-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:pointer-events-none disabled:opacity-50 after:absolute after:inset-y-0 after:left-[3px] after:my-auto after:h-5 after:w-5 after:rounded-full after:bg-white after:shadow-sm after:transition-transform checked:after:translate-x-5 checked:after:bg-primary-foreground",
        className,
      )}
    />
  );
});

Switch.displayName = "Switch";
