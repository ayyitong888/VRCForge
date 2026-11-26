import { forwardRef, type InputHTMLAttributes } from "react";
import { cn } from "../../lib/utils";

export type InputProps = Omit<InputHTMLAttributes<HTMLInputElement>, "size"> & {
  size?: "sm" | "md";
};

/** The themed single-line field used by configuration surfaces. */
export const Input = forwardRef<HTMLInputElement, InputProps>(function Input({ className, size = "md", spellCheck = false, autoCorrect = "off", autoCapitalize = "off", ...props }, ref) {
  return (
    <input
      ref={ref}
      className={cn(
        "min-w-0 rounded-md border border-input bg-background px-3 text-sm text-foreground transition-colors placeholder:text-muted-foreground/60 focus:border-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:pointer-events-none disabled:opacity-50",
        size === "sm" ? "h-9" : "h-10",
        className,
      )}
      spellCheck={spellCheck}
      autoCorrect={autoCorrect}
      autoCapitalize={autoCapitalize}
      {...props}
    />
  );
});

Input.displayName = "Input";
